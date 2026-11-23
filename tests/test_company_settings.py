"""Страница настроек компании: свой оверлей, живой мир, сценарий не переписывается."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.algorithm import PARAM_SPECS, POSITION_SHARE_DEFAULT
from tksim.forwarder_algorithm import default_document
from tksim.ledger import daily_fixed_rub
from tksim.scenario import (
    TUNING_FIELDS,
    CarrierTuning,
    load_scenario,
    scenario_path,
    with_company_algorithm,
    with_company_tuning,
)
from tksim.sim.planner import _free_slot
from tksim.web.app import create_app
from tksim.web.company_settings import SCHEME_FIELDS, load_company_overlay, patch_from_company
from tksim.web.session import LiveSession
from tksim.world.engine import Binding


def _app(tmp_path: Path, db: str = "web.sqlite"):
    return create_app(
        db_path=tmp_path / db,
        seed=4,
        autostart=False,
        settings_path=tmp_path / "system.json",
        company_settings_path=tmp_path / "companies.json",
    )


def _body(client: TestClient, company_id: str) -> dict:
    payload = client.get(f"/api/companies/{company_id}/settings").json()
    return {
        key: value
        for key, value in payload.items()
        if key not in {"id", "name", "kind", "companies", "cities", "fleet_pending"}
    }


def test_company_page_reads_scenario_defaults(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/settings/companies").status_code == 200
        assert client.get("/company/нет-такой/settings").status_code == 404
        page = client.get("/company/ТК1/settings")
        assert page.status_code == 200
        assert "Домашний город" in page.text
        assert "Фиксированные расходы" in page.text
        assert "Окно ожидания лучшего / «в круг»" in page.text
        assert "Пауза ради выгодного / «в круг»" in page.text
        assert "маржу машины плюс 5 пунктов" in page.text
        carrier = client.get("/api/companies/ТК1/settings").json()
        assert carrier["home"] == "msk"
        assert carrier["cost_rub_per_km"] == 75
        assert carrier["empty_cost_rub_per_km"] == 60
        assert carrier["second_leg_profit_lift_pct"] == 0
        assert carrier["rate_refresh_hours"] == 1
        assert carrier["fleet_size"] == 5
        assert carrier["fixed_cost_rub_per_month"] == 600_000
        assert carrier["max_open_trips"] == 2
        assert carrier["margin_pct"] == 15
        assert carrier["fanout_panda"] == 3
        assert carrier["cancel_rating_penalty"] == 1
        assert carrier["delivery_rating_increment"] == 1
        assert carrier["carrier_offer_window_min"] == 0
        assert carrier["carrier_offer_window_max"] == 20
        assert carrier["carrier_stall_max_min"] == 40
        assert "Себестоимость порожнего пробега" in page.text
        assert "Прибавка второго плеча" in page.text
        assert "Опрос перед сделкой" in page.text
        # Прибавка — дополнительное ограничение: основное правило второго плеча — сравнение с альтернативами.
        assert "Дополнительное ограничение, по умолчанию 0." in page.text
        assert "не хуже альтернатив" in page.text
        forwarder_page = client.get("/company/Эксп1/settings").text
        assert 'id="sec-fleet" data-for="carrier"' in forwarder_page
        assert 'id="sec-margin" data-for="forwarder"' in forwarder_page
        forwarder = client.get("/api/companies/Эксп2/settings").json()
        assert "cost_rub_per_km" not in forwarder
        assert "empty_cost_rub_per_km" not in forwarder
        assert "second_leg_profit_lift_pct" not in forwarder
        assert "rate_refresh_hours" not in forwarder
        assert "fleet_size" not in forwarder
        assert forwarder["home"] == "yar"
        assert forwarder["fixed_cost_rub_per_month"] == 600_000
        assert forwarder["delivery_rating_increment"] == 1


def test_save_changes_one_company_and_survives_restart(tmp_path: Path) -> None:
    source = scenario_path().read_text(encoding="utf-8")
    app = _app(tmp_path)
    with TestClient(app) as client:
        body = _body(client, "ТК2")
        body["margin_pct"] = 18
        body["cost_rub_per_km"] = 80
        body["home"] = "kzn"
        body["fixed_cost_rub_per_month"] = 100_000
        body["max_open_trips"] = 1
        body["fanout_local"] = 1
        body["carrier_offer_window_min"] = 4
        body["carrier_offer_window_max"] = 9
        saved = client.post("/api/companies/ТК2/settings", json=body)
        assert saved.status_code == 200
        assert saved.json()["margin_pct"] == 18
        session = client.app.state.session
        company = session.engine.scenario.find_company("ТК2")
        assert company.policy.margin_pct == 18
        assert company.policy.max_open_trips == 1
        assert company.cost_rub_per_km == 80
        assert company.home_city == "kzn"
        other = session.engine.scenario.find_company("ТК1")
        assert other.policy.margin_pct == 15
        assert other.cost_rub_per_km == 75
        assert session.engine.scenario.policy.open_dialogs_max == 10
        cities = {truck.truck_id: truck.city for truck in session.engine.trucks.values() if truck.company_id == "ТК2"}
        assert cities
        specs = [spec for spec in session.engine.scenario.trucks if spec.company_id == "ТК2"]
        assert {spec.home_city for spec in specs} == {"kzn"}
        # Стоящие машины не переезжают вместе с домом.
        assert set(cities) == {spec.truck_id for spec in specs}
    assert scenario_path().read_text(encoding="utf-8") == source
    stored = json.loads((tmp_path / "companies.json").read_text(encoding="utf-8"))
    assert stored["ТК2"]["margin_pct"] == 18
    assert "ТК1" not in stored

    again = LiveSession(
        tmp_path / "fresh.sqlite",
        seed=4,
        settings_path=tmp_path / "system.json",
        company_settings_path=tmp_path / "companies.json",
    )
    try:
        restored = again.engine.scenario.find_company("ТК2")
        assert restored.policy.margin_pct == 18
        assert restored.home_city == "kzn"
        assert restored.fixed_cost_rub_per_month == 100_000
        assert again.engine.scenario.find_company("Эксп1").policy.margin_pct == 15
    finally:
        again.close()


def test_invalid_company_settings_do_not_write(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        body = _body(client, "Эксп1")
        body["home"] = "нет"
        assert client.post("/api/companies/Эксп1/settings", json=body).status_code == 422
        body["home"] = "msk"
        body["home_min_profit_pct"] = 5
        refused = client.post("/api/companies/Эксп1/settings", json=body)
        assert refused.status_code == 422
        assert "не читаются" in refused.json()["detail"]
        body.pop("home_min_profit_pct")
        body["cost_rub_per_km"] = 75
        assert client.post("/api/companies/Эксп1/settings", json=body).status_code == 422
        carrier = _body(client, "ТК1")
        carrier["carrier_offer_window_min"] = 10
        carrier["carrier_offer_window_max"] = 3
        assert client.post("/api/companies/ТК1/settings", json=carrier).status_code == 422
        assert client.app.state.session.engine.scenario.find_company("Эксп1").policy.margin_pct == 15
    assert not (tmp_path / "companies.json").exists()


@pytest.mark.parametrize("company_id,other_id", [("Эксп1", "ТК1"), ("ТК1", "Эксп1")])
@pytest.mark.parametrize("increment", [0.0, 0.25])
def test_delivery_increment_updates_live_rating_and_survives_restart(
    tmp_path: Path, company_id: str, other_id: str, increment: float
) -> None:
    with TestClient(_app(tmp_path)) as client:
        sim = client.app.state.session.sim
        sim._rating(company_id, other_id).delivered.update({"C-1", "C-2"})
        sim._rating(other_id, company_id).delivered.update({"C-1", "C-2"})
        assert sim._score(company_id, other_id) == 2.0
        body = _body(client, company_id)
        body["delivery_rating_increment"] = increment
        saved = client.post(f"/api/companies/{company_id}/settings", json=body)
        assert saved.status_code == 200
        assert saved.json()["delivery_rating_increment"] == increment
        assert sim._score(company_id, other_id) == 2 * increment
        assert sim._score(other_id, company_id) == 2.0
        assert client.get(f"/api/companies/{company_id}/settings/defaults").json()["delivery_rating_increment"] == 1
        system = client.get("/api/settings").json()
        assert client.post("/api/settings", json=system).status_code == 200
        assert _body(client, company_id)["delivery_rating_increment"] == increment

    with TestClient(_app(tmp_path, "again.sqlite")) as client:
        assert _body(client, company_id)["delivery_rating_increment"] == increment
        assert _body(client, other_id)["delivery_rating_increment"] == 1


def test_legacy_company_overlay_keeps_new_settings_from_scenario(tmp_path: Path) -> None:
    scenario = load_scenario()
    scenario = replace(
        scenario,
        companies=tuple(
            replace(
                company,
                policy=replace(company.policy, delivery_rating_increment=0.5),
                rate_refresh_hours=6.0 if company.kind == "carrier" else None,
            )
            for company in scenario.companies
        ),
    )
    body = patch_from_company(scenario, "ТК1").to_dict()
    body.pop("delivery_rating_increment")
    body.pop("empty_cost_rub_per_km")
    body.pop("second_leg_profit_lift_pct")
    body.pop("rate_refresh_hours")
    body["margin_pct"] = 18
    path = tmp_path / "companies.json"
    path.write_text(json.dumps({"ТК1": body}), encoding="utf-8")
    restored = load_company_overlay(scenario, path).find_company("ТК1")
    assert restored.policy.delivery_rating_increment == 0.5
    assert restored.empty_cost_rub_per_km == 60
    assert restored.second_leg_profit_lift_pct == 0
    assert restored.rate_refresh_hours == 6
    assert restored.policy.margin_pct == 18


@pytest.mark.parametrize("bad", [-1, True, "0.5", None])
def test_invalid_delivery_increment_does_not_change_company(tmp_path: Path, bad: object) -> None:
    with TestClient(_app(tmp_path)) as client:
        body = _body(client, "Эксп1")
        body["delivery_rating_increment"] = bad
        assert client.post("/api/companies/Эксп1/settings", json=body).status_code == 422
        assert _body(client, "Эксп1")["delivery_rating_increment"] == 1
    assert not (tmp_path / "companies.json").exists()


def test_fleet_size_adds_and_drops_idle_trucks(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        body = _body(client, "ТК3")
        body["fleet_size"] = 6
        assert client.post("/api/companies/ТК3/settings", json=body).status_code == 200
        trucks = client.app.state.session.engine.trucks
        assert "ТК3-6" in trucks
        assert trucks["ТК3-6"].state == "free"
        trucks["ТК3-6"].state = "in_transit"
        trucks["ТК3-6"].cargo_id = "C-BUSY"
        body["fleet_size"] = 5
        saved = client.post("/api/companies/ТК3/settings", json=body)
        assert saved.status_code == 200
        assert saved.json()["fleet_pending"] == ["ТК3-6"]
        assert "ТК3-6" in client.app.state.session.engine.trucks
        assert client.app.state.session.engine.scenario.find_company("ТК3").fleet_size == 5


def test_max_open_trips_blocks_a_second_plan(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        body = _body(client, "ТК1")
        body["max_open_trips"] = 1
        assert client.post("/api/companies/ТК1/settings", json=body).status_code == 200
        engine = client.app.state.session.engine
        truck = engine.trucks["ТК1-1"]
        now = engine.clock.now
        truck.bindings.append(Binding("C-X", "msk", "kzn", now, now + timedelta(hours=4)))
        assert _free_slot(engine, truck) is None
        other = engine.trucks["ТК2-1"]
        other.bindings.append(Binding("C-Y", "vlg", "msk", now, now + timedelta(hours=4)))
        assert _free_slot(engine, other) is not None


def test_fixed_cost_change_keeps_posted_days(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        sim = client.app.state.session.sim
        sim.engine.advance_to(datetime.fromisoformat("2026-11-02T18:00:00+03:00"))
        assert sim.earned_profit("Эксп1") == -20_000
        body = _body(client, "Эксп1")
        body["fixed_cost_rub_per_month"] = 100_000
        assert client.post("/api/companies/Эксп1/settings", json=body).status_code == 200
        sim = client.app.state.session.sim
        sim.engine.advance_to(datetime.fromisoformat("2026-11-03T18:00:00+03:00"))
        sim._accrue_fixed_costs()
        rows = [entry for entry in sim.ledger if entry.company_id == "Эксп1"]
        assert [entry.cargo_id for entry in rows] == ["fixed:2026-11-02", "fixed:2026-11-03"]
        assert rows[0].profit_rub == -20_000
        assert rows[1].profit_rub == -daily_fixed_rub(100_000, 2026, 11)
        assert sim.earned_profit("Эксп1") == rows[0].profit_rub + rows[1].profit_rub


def test_system_settings_keep_company_margin(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        body = _body(client, "Эксп3")
        body["margin_floor_pct"] = 7
        assert client.post("/api/companies/Эксп3/settings", json=body).status_code == 200
        system = client.get("/api/settings").json()
        assert client.post("/api/settings", json=system).status_code == 200
        company = client.app.state.session.engine.scenario.find_company("Эксп3")
        assert company.policy.margin_floor_pct == 7
        assert company.policy.open_dialogs_max == system["policy"]["open_dialogs_max"]


_TUNING_LABEL = {spec.key: spec.label for spec in PARAM_SPECS}


def _trucks(engine, company_id: str) -> dict[str, tuple]:
    return {
        truck.truck_id: (
            truck.state,
            truck.city,
            truck.cargo_id,
            tuple((binding.cargo_id, binding.origin, binding.dest) for binding in truck.bindings),
        )
        for truck in engine.trucks.values()
        if truck.company_id == company_id
    }


def test_threshold_fields_roundtrip_and_reject_empty(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        page = client.get("/company/ТК1/settings").text
        for key in TUNING_FIELDS:
            assert _TUNING_LABEL[key] in page
            assert f'data-key="{key}"' in page
        assert 'id="sec-threshold" data-for="carrier"' in page
        assert 'id="copy-settings"' in page
        carrier = client.get("/api/companies/ТК1/settings").json()
        assert {key: carrier[key] for key in TUNING_FIELDS} == {
            "home_direction_margin": 4,
            "idle_margin_discount": 1,
            "chain_surcharge": 3,
            "round_trip_margin_pct": 5,
            "concession_step": 0,
        }
        forwarder = client.get("/api/companies/Эксп1/settings").json()
        assert not set(TUNING_FIELDS) & set(forwarder)
        scheme = client.get("/api/companies/ТК1/algorithm").json()["algorithm"]
        body = _body(client, "ТК1")
        body["home_direction_margin"] = 0
        body["idle_margin_discount"] = 0
        body["chain_surcharge"] = -1.5
        body["round_trip_margin_pct"] = 0
        body["concession_step"] = 0
        saved = client.post("/api/companies/ТК1/settings", json=body)
        assert saved.status_code == 200
        assert {key: saved.json()[key] for key in TUNING_FIELDS} == {key: body[key] for key in TUNING_FIELDS}
        assert {key: _body(client, "ТК1")[key] for key in TUNING_FIELDS} == {key: body[key] for key in TUNING_FIELDS}
        company = client.app.state.session.sim._company("ТК1")
        assert company.tuning == CarrierTuning(0, 0, -1.5, 0, 0)
        assert company.flow.params.home_direction_margin == 0
        assert company.flow.params.chain_surcharge == -1.5
        assert company.flow.params.concession_step == 0
        assert company.flow.params.out_direction_margin == scheme["params"]["out_direction_margin"]
        updated = client.get("/api/companies/ТК1/algorithm").json()["algorithm"]
        assert updated["nodes"] == scheme["nodes"]
        assert updated["edges"] == scheme["edges"]
        assert updated["params"]["home_direction_margin"] == 0
        assert client.app.state.session.sim._company("ТК2").tuning == CarrierTuning()
        defaults = client.get("/api/companies/ТК1/settings/defaults").json()
        assert defaults["home_direction_margin"] == 4
        assert defaults["concession_step"] == 0
        empty = dict(body)
        empty["concession_step"] = None
        refused = client.post("/api/companies/ТК1/settings", json=empty)
        assert refused.status_code == 422
        assert "нужно число" in refused.json()["detail"]
        assert "Шаг уступки" in refused.json()["detail"]
        empty["concession_step"] = ""
        assert client.post("/api/companies/ТК1/settings", json=empty).status_code == 422
        body["rate_refresh_hours"] = 0
        saved_zero = client.post("/api/companies/ТК1/settings", json=body)
        assert saved_zero.status_code == 200
        assert saved_zero.json()["rate_refresh_hours"] == 0
        assert client.app.state.session.sim._company("ТК1").rate_refresh_hours == 0
        blank = dict(body)
        blank["rate_refresh_hours"] = None
        refused_hour = client.post("/api/companies/ТК1/settings", json=blank)
        assert refused_hour.status_code == 422
        assert "Опрос перед сделкой" in refused_hour.json()["detail"]
        assert "нужно число" in refused_hour.json()["detail"]
        blank["rate_refresh_hours"] = ""
        assert client.post("/api/companies/ТК1/settings", json=blank).status_code == 422
        blank["rate_refresh_hours"] = -1
        assert client.post("/api/companies/ТК1/settings", json=blank).status_code == 422
        missing_hour = dict(body)
        missing_hour.pop("rate_refresh_hours")
        assert client.post("/api/companies/ТК1/settings", json=missing_hour).status_code == 422
        assert _body(client, "ТК1")["rate_refresh_hours"] == 0
        missing = dict(body)
        missing.pop("round_trip_margin_pct")
        assert client.post("/api/companies/ТК1/settings", json=missing).status_code == 422
        assert _body(client, "ТК1")["round_trip_margin_pct"] == 0
        assert _body(client, "ТК1")["concession_step"] == 0
        forwarder_body = _body(client, "Эксп1")
        forwarder_body["home_direction_margin"] = 9
        assert client.post("/api/companies/Эксп1/settings", json=forwarder_body).status_code == 422

    with TestClient(_app(tmp_path, "again.sqlite")) as client:
        assert {key: _body(client, "ТК1")[key] for key in TUNING_FIELDS} == {
            "home_direction_margin": 0,
            "idle_margin_discount": 0,
            "chain_surcharge": -1.5,
            "round_trip_margin_pct": 0,
            "concession_step": 0,
        }
        assert client.get("/api/companies/ТК1/algorithm").json()["algorithm"]["params"]["chain_surcharge"] == -1.5
        assert _body(client, "ТК1")["rate_refresh_hours"] == 0
        assert _body(client, "ТК2")["home_direction_margin"] == 4


def test_legacy_overlay_keeps_threshold_already_on_the_company(tmp_path: Path) -> None:
    scenario = with_company_tuning(load_scenario(), "ТК1", CarrierTuning(home_direction_margin=9, concession_step=2))
    body = patch_from_company(scenario, "ТК1").to_dict()
    for key in TUNING_FIELDS:
        body.pop(key)
    body["margin_pct"] = 18
    path = tmp_path / "companies.json"
    path.write_text(json.dumps({"ТК1": body}), encoding="utf-8")
    restored = load_company_overlay(scenario, path).find_company("ТК1")
    assert restored.tuning == CarrierTuning(home_direction_margin=9, concession_step=2)
    assert restored.flow.params.home_direction_margin == 9
    assert restored.flow.params.concession_step == 2
    assert restored.policy.margin_pct == 18
    assert restored.name == "ТК1"


def test_other_carrier_params_live_on_the_company_page_and_in_the_scheme(tmp_path: Path) -> None:
    """Учёт ценности города и остальные «Параметры ТК» правятся на странице компании: те же числа схемы."""
    with TestClient(_app(tmp_path)) as client:
        page = client.get("/company/ТК1/settings").text
        for key in SCHEME_FIELDS:
            assert _TUNING_LABEL[key] in page
            assert f'data-key="{key}"' in page
        assert 'id="sec-exit" data-for="carrier"' in page
        scheme = client.get("/api/companies/ТК1/algorithm").json()["algorithm"]
        carrier = client.get("/api/companies/ТК1/settings").json()
        assert {key: carrier[key] for key in SCHEME_FIELDS} == {key: scheme["params"][key] for key in SCHEME_FIELDS}
        assert carrier["position_value_share_pct"] == POSITION_SHARE_DEFAULT
        assert carrier["hold_for_own_cargo"] is True
        assert not set(SCHEME_FIELDS) & set(client.get("/api/companies/Эксп1/settings").json())

        body = _body(client, "ТК1")
        body["position_value_share_pct"] = 20
        body["hold_for_own_cargo"] = False
        body["margin_max"] = 25
        saved = client.post("/api/companies/ТК1/settings", json=body)
        assert saved.status_code == 200
        assert saved.json()["position_value_share_pct"] == 20
        params = client.app.state.session.sim._company("ТК1").flow.params
        assert params.position_value_share_pct == 20
        assert params.hold_for_own_cargo is False
        assert params.margin_max == 25
        updated = client.get("/api/companies/ТК1/algorithm").json()["algorithm"]
        assert updated["nodes"] == scheme["nodes"]
        assert updated["edges"] == scheme["edges"]
        assert updated["params"]["position_value_share_pct"] == 20
        assert updated["params"]["hold_for_own_cargo"] is False
        assert client.app.state.session.sim._company("ТК2").flow.params.position_value_share_pct == POSITION_SHARE_DEFAULT
        assert client.get("/api/companies/ТК1/settings/defaults").json()["position_value_share_pct"] == POSITION_SHARE_DEFAULT

        negative = dict(body, position_value_share_pct=-1)
        refused = client.post("/api/companies/ТК1/settings", json=negative)
        assert refused.status_code == 422
        assert "Учёт ценности города" in refused.json()["detail"]
        crossed = dict(body, margin_min=40)
        assert client.post("/api/companies/ТК1/settings", json=crossed).status_code == 422
        missing = dict(body)
        missing.pop("position_value_share_pct")
        assert client.post("/api/companies/ТК1/settings", json=missing).status_code == 422
        assert _body(client, "ТК1")["position_value_share_pct"] == 20

        # Правка в схеме видна на странице компании: число одно.
        updated["params"]["position_value_share_pct"] = 70
        assert client.post("/api/companies/ТК1/algorithm", json=updated).status_code == 200
        assert _body(client, "ТК1")["position_value_share_pct"] == 70

    with TestClient(_app(tmp_path, "again.sqlite")) as client:
        body = _body(client, "ТК1")
        assert body["position_value_share_pct"] == 70
        assert body["hold_for_own_cargo"] is False
        assert body["margin_max"] == 25
        assert _body(client, "ТК2")["position_value_share_pct"] == POSITION_SHARE_DEFAULT


def test_legacy_overlay_keeps_other_carrier_params(tmp_path: Path) -> None:
    scenario = load_scenario()
    company = scenario.find_company("ТК1")
    flow = replace(company.flow, params=replace(company.flow.params, position_value_share_pct=30.0))
    scenario = with_company_algorithm(scenario, "ТК1", flow)
    body = patch_from_company(scenario, "ТК1").to_dict()
    for key in SCHEME_FIELDS:
        body.pop(key)
    path = tmp_path / "companies.json"
    path.write_text(json.dumps({"ТК1": body}), encoding="utf-8")
    restored = load_company_overlay(scenario, path).find_company("ТК1")
    assert restored.flow.params.position_value_share_pct == 30
    assert restored.flow.nodes == company.flow.nodes


def test_copy_settings_leaves_name_trucks_and_other_companies(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        source = _body(client, "ТК2")
        source["home"] = "kzn"
        source["fixed_cost_rub_per_month"] = 100_000
        source["cost_rub_per_km"] = 81
        source["empty_cost_rub_per_km"] = 55
        source["second_leg_profit_lift_pct"] = 15
        source["rate_refresh_hours"] = 4
        source["margin_pct"] = 19
        source["carrier_offer_window_min"] = 3
        source["carrier_offer_window_max"] = 11
        source["fleet_size"] = 7
        source["home_direction_margin"] = 6.5
        source["idle_margin_discount"] = 0
        source["chain_surcharge"] = 2
        source["round_trip_margin_pct"] = 8
        source["concession_step"] = 1.5
        assert client.post("/api/companies/ТК2/settings", json=source).status_code == 200
        session = client.app.state.session
        engine = session.engine
        truck = engine.trucks["ТК1-1"]
        now = engine.clock.now
        truck.state = "in_transit"
        truck.city = "kzn"
        truck.cargo_id = "C-KEEP"
        truck.bindings.append(Binding("C-KEEP", "msk", "kzn", now, now + timedelta(hours=4)))
        names = {company.company_id: company.name for company in engine.scenario.companies}
        trucks = {company_id: _trucks(engine, company_id) for company_id in ("ТК1", "ТК2", "ТК3")}
        fleet = {
            company_id: engine.scenario.find_company(company_id).fleet_size for company_id in ("ТК1", "ТК2", "ТК3")
        }
        third = _body(client, "ТК3")
        journal = len(session.journal)
        deals = set(session.sim.deals)
        ledger = len(session.sim.ledger)
        parameters = list(session.sim.parameter_journal)
        refused = client.post("/api/companies/ТК1/settings/copy", json={})
        assert refused.status_code == 422
        assert client.post("/api/companies/ТК1/settings/copy", json={"source": "ТК1"}).status_code == 422
        assert client.post("/api/companies/ТК1/settings/copy", json={"source": "Эксп1"}).status_code == 422
        assert client.post("/api/companies/Эксп1/settings/copy", json={"source": "ТК2"}).status_code == 422
        assert client.post("/api/companies/ТК1/settings/copy", json={"source": "нет"}).status_code == 422
        assert _body(client, "ТК1")["cost_rub_per_km"] == 75
        copied = client.post("/api/companies/ТК1/settings/copy", json={"source": "ТК2"})
        assert copied.status_code == 200
        current = _body(client, "ТК1")
        for key, value in _body(client, "ТК2").items():
            if key == "fleet_size":
                assert current[key] == fleet["ТК1"]
            else:
                assert current[key] == value
        assert current["fleet_size"] == 5
        assert current["home_direction_margin"] == 6.5
        assert current["idle_margin_discount"] == 0
        assert current["concession_step"] == 1.5
        assert copied.json()["name"] == names["ТК1"]
        assert {company.company_id: company.name for company in engine.scenario.companies} == names
        assert _trucks(engine, "ТК1") == trucks["ТК1"]
        assert _trucks(engine, "ТК2") == trucks["ТК2"]
        assert _trucks(engine, "ТК3") == trucks["ТК3"]
        assert engine.scenario.find_company("ТК2").fleet_size == fleet["ТК2"] == 7
        assert engine.scenario.find_company("ТК3").fleet_size == fleet["ТК3"]
        assert _body(client, "ТК3") == third
        assert _body(client, "ТК2")["home"] == "kzn"
        assert _body(client, "ТК2")["home_direction_margin"] == 6.5
        assert engine.scenario.find_company("ТК3").tuning == CarrierTuning()
        assert engine.scenario.find_company("ТК2").tuning.home_direction_margin == 6.5
        assert len(session.journal) == journal
        assert set(session.sim.deals) == deals
        assert len(session.sim.ledger) == ledger
        assert session.sim.parameter_journal == parameters
        assert "ТК1-6" not in engine.trucks
        assert "ТК2-6" in engine.trucks


def _forwarder_scheme(hours: int) -> dict:
    document = default_document()
    node = next(item for item in document["nodes"] if item["id"] == "step_later")
    node["params"] = {"hours": hours}
    return document


def test_copy_forwarder_settings_leaves_name_and_other_companies(tmp_path: Path) -> None:
    """Копирование переносит настройки экспедитора и не трогает имя, схему и чужие компании."""
    with TestClient(_app(tmp_path)) as client:
        page = client.get("/company/Эксп1/settings").text
        assert 'id="copy-settings"' in page
        script = client.get("/static/company-settings.js").text
        assert "Скопировать настройки с другого экспедитора" in script
        assert "Выберите экспедитора" in script
        source = _body(client, "Эксп2")
        source["home"] = "kzn"
        source["fixed_cost_rub_per_month"] = 100_000
        source["max_open_trips"] = 1
        source["margin_pct"] = 22
        source["margin_floor_pct"] = 8
        source["margin_lift_max_pct"] = 4
        source["margin_cut_after_min"] = 15
        source["margin_cut_points"] = 3
        source["next_round_hours"] = 4
        source["fanout_local"] = 1
        source["fanout_panda"] = 2
        source["cancel_rating_penalty"] = 2.5
        source["delivery_rating_increment"] = 0
        source["forwarder_collect_min"] = 25
        source["forwarder_collect_floor_real_s"] = 3
        source["forwarder_deal_wait_min"] = 40
        source["forwarder_deal_wait_floor_real_s"] = 4
        source["carrier_offer_window_min"] = 2
        source["carrier_offer_window_max"] = 9
        source["carrier_stall_max_min"] = 12
        source["carrier_stall_floor_real_s"] = 5
        assert client.post("/api/companies/Эксп2/settings", json=source).status_code == 200
        assert client.post("/api/companies/Эксп1/algorithm", json=_forwarder_scheme(1)).status_code == 200
        assert client.post("/api/companies/Эксп2/algorithm", json=_forwarder_scheme(6)).status_code == 200
        session = client.app.state.session
        engine = session.engine
        names = {company.company_id: company.name for company in engine.scenario.companies}
        third = _body(client, "Эксп3")
        schemes = {
            company_id: client.get(f"/api/companies/{company_id}/algorithm").json()["algorithm"]
            for company_id in ("Эксп1", "Эксп2", "Эксп3")
        }
        journal = len(session.journal)
        deals = set(session.sim.deals)
        ledger = len(session.sim.ledger)
        parameters = list(session.sim.parameter_journal)
        assert client.post("/api/companies/Эксп1/settings/copy", json={}).status_code == 422
        assert client.post("/api/companies/Эксп1/settings/copy", json={"source": "Эксп1"}).status_code == 422
        assert client.post("/api/companies/Эксп1/settings/copy", json={"source": "ТК1"}).status_code == 422
        assert client.post("/api/companies/Эксп1/settings/copy", json={"source": "нет"}).status_code == 422
        assert _body(client, "Эксп1")["margin_pct"] == 15
        copied = client.post("/api/companies/Эксп1/settings/copy", json={"source": "Эксп2"})
        assert copied.status_code == 200
        current = _body(client, "Эксп1")
        assert current == _body(client, "Эксп2")
        assert current["home"] == "kzn"
        assert current["margin_pct"] == 22
        assert current["fanout_local"] == 1
        assert current["forwarder_collect_min"] == 25
        assert copied.json()["name"] == names["Эксп1"] == "Эксп1"
        assert copied.json()["name"] != names["Эксп2"]
        assert {company.company_id: company.name for company in engine.scenario.companies} == names
        assert engine.scenario.find_company("Эксп1").forwarder_algorithm is not None
        assert _body(client, "Эксп3") == third
        assert _body(client, "Эксп2")["home"] == "kzn"
        assert _body(client, "Эксп2")["margin_pct"] == 22
        for company_id, scheme in schemes.items():
            assert client.get(f"/api/companies/{company_id}/algorithm").json()["algorithm"] == scheme
        assert len(session.journal) == journal
        assert set(session.sim.deals) == deals
        assert len(session.sim.ledger) == ledger
        assert session.sim.parameter_journal == parameters
        assert not any(truck.company_id == "Эксп1" for truck in engine.trucks.values())


def test_fanout_is_read_from_the_company(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        body = _body(client, "Эксп1")
        body["fanout_local"] = 1
        assert client.post("/api/companies/Эксп1/settings", json=body).status_code == 200
        sim = client.app.state.session.sim
        targets = sim.forwarder._targets("Эксп1", None)
        assert len(targets) == 1
        assert len(sim.forwarder._targets("Эксп2", None)) == 3
