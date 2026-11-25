"""Страница настроек системы: оверлей JSON, живой мир, загрузчик сценария не трогаем."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from test_unclaimed_raise import _ati
from tksim.cargo.generator import CargoGenerator
from tksim.cargo.ladder import make_ladder
from tksim.cargo.model import Cargo
from tksim.rates.provider import GapRateProvider
from tksim.scenario import Scenario, load_scenario, scenario_path
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.web.session import LiveSession
from tksim.web.settings import SystemSettings, apply_system_settings, load_system_settings, system_settings_path
from tksim.world.engine import WorldEngine


def test_ladder_step_hours_scales_price_clock(scenario: Scenario, tmp_path: Path) -> None:
    tuned = replace(scenario, cargo=replace(scenario.cargo, ladder_step_hours=2))
    engine = WorldEngine(tuned, seed=1, db_path=tmp_path / "ladder.sqlite")
    try:
        sim = WorldSim(engine, _ati(), seed=1)
        assert sim._ladder_step_seconds() == 2 * 3600
        created = tuned.clock_start
        ladder = make_ladder(10_000, 5, ceiling_rub=1_000_000)
        cargo = Cargo(
            cargo_id="C-STEP",
            owner_company_id="Эксп1",
            visibility=("Эксп1",),
            shared=False,
            channel="private",
            origin="msk",
            dest="kzn",
            origin_city_id=3611,
            dest_city_id=80,
            weight_t=20.0,
            body_type="tent",
            created_at=created,
            price_rub=ladder.start_rub,
            source="average_prices",
            vat_basis="without_vat",
            demo=True,
            ladder=ladder,
        )
        sim.cargos[cargo.cargo_id] = cargo
        assert sim._next_price_at() == created + timedelta(hours=2)
        engine.clock.jump_to(created + timedelta(hours=3))
        assert sim._next_price_at() == created + timedelta(hours=4)
        sim._refresh()
        assert cargo.price_rub == ladder.price_after(1)
        assert sim.price_raises[-1].sim_at == created + timedelta(hours=2)
    finally:
        engine.close()

    plain = WorldEngine(scenario, seed=1, db_path=tmp_path / "plain.sqlite")
    try:
        assert WorldSim(plain, GapRateProvider(), seed=1)._ladder_step_seconds() == 3600
    finally:
        plain.close()


def test_default_settings_path_sits_beside_scenario() -> None:
    assert system_settings_path() == scenario_path().with_name("system_settings.json")


def test_loader_ignores_overlay_session_reads_it(tmp_path: Path) -> None:
    path = tmp_path / "system_settings.json"
    path.write_text("{не json", encoding="utf-8")
    assert load_scenario().speed_kmh == 70
    assert load_scenario().cargo.ladder_step_hours == 1
    path.unlink()
    app = create_app(db_path=tmp_path / "read.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        body = client.get("/api/settings").json()
        body["movement"]["speed_kmh"] = 510
        saved = client.post("/api/settings", json=body)
        assert saved.status_code == 200
    assert load_scenario().speed_kmh == 70
    fresh = LiveSession(tmp_path / "again.sqlite", seed=4, settings_path=path)
    try:
        assert fresh.engine.scenario.speed_kmh == 510
        assert fresh.system.speed_kmh == 510
    finally:
        fresh.close()


def test_settings_page_and_header_links(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "page.sqlite", seed=4, autostart=False, settings_path=tmp_path / "none.json")
    with TestClient(app) as client:
        page = client.get("/settings")
        assert page.status_code == 200
        assert "Окно погрузки" not in page.text
        assert "Погрузка, часы" not in page.text
        assert "Длительность погрузки/разгрузки" in page.text
        assert "Себестоимость порожнего пробега" not in page.text
        assert "Порожний подгон, доля ₽/км" not in page.text
        assert "Расстановка машин — со следующего сброса." in page.text
        assert 'data-key="cargo.ladder_step_hours"' in page.text
        assert 'data-key="cargo.solo_start_markup_pct"' in page.text
        assert 'data-key="cargo.solo_ceiling_markup_pct"' in page.text
        assert 'data-key="sim_hour_seconds"' in page.text
        assert "Сохранить" in page.text
        assert "/static/settings-kit.js" in page.text
        script = client.get("/static/settings-kit.js").text
        assert "input.value" in script
        assert 'href="/settings"' in client.get("/").text
        assert 'href="/settings"' in client.get("/company/ТК1").text


def test_get_returns_scenario_post_applies_and_bad_payload_keeps_the_file(tmp_path: Path) -> None:
    toml_bytes = scenario_path().read_bytes()
    local_path = scenario_path().with_name("system_settings.json")
    local_bytes = local_path.read_bytes() if local_path.exists() else None
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        session = client.app.state.session
        current = client.get("/api/settings")
        assert current.status_code == 200
        body = current.json()
        assert body["day"] == {"start": "08:00", "end": "18:00", "dialog_cutoff_min": 20}
        assert body["speed"]["default_local"] == 60
        assert body["movement"] == {
            "speed_kmh": 70,
            "load_unload_hours": 2,
        }
        assert body["policy"] == {"open_dialogs_max": 10, "start_trucks": "random"}
        assert body["cargo"]["carrier_per_day"] == 2
        assert body["cargo"]["forwarder_per_day"] == 3
        assert body["cargo"]["shared_per_day"] == 4
        assert "home_origin_bias" not in body["cargo"]
        assert body["cargo"]["shared_min"] == 2
        assert body["cargo"]["shared_max"] == 4
        assert body["cargo"]["expire_days"] == 7
        assert "load_window_days_min" not in body["cargo"]
        assert "load_window_days_max" not in body["cargo"]
        assert body["cargo"]["ladder_step_hours"] == 1
        assert body["cargo"]["solo_start_markup_pct"] == 15
        assert body["cargo"]["solo_ceiling_markup_pct"] == 10
        assert body["journal"] == {
            "journal_query_limit": 80,
            "journal_limit_max": 500,
            "journal_limit": 100,
            "journal_cap": 2000,
        }
        assert body["sim_hour_seconds"] == 3600
        assert not path.exists()

        homes = {spec.truck_id: spec.home_city for spec in session.engine.scenario.trucks}
        cities_before = {truck_id: truck.city for truck_id, truck in session.engine.trucks.items()}
        streams_before = [(stream.salt, stream.next_at) for stream in session.sim.generator._streams]
        session.journal = [
            {
                "id": index,
                "sim_at": "2026-11-02T06:00:00+03:00",
                "type": "clock",
                "companies": ["ТК1"],
                "title": str(index),
                "detail": {},
            }
            for index in range(10)
        ]

        body["day"] = {"start": "07:00", "end": "19:00", "dialog_cutoff_min": 30}
        body["movement"] = {"speed_kmh": 480, "load_unload_hours": 3}
        body["policy"] = {"open_dialogs_max": 7, "start_trucks": "home"}
        body["cargo"].update(
            carrier_per_day=2.5,
            forwarder_per_day=0.5,
            shared_per_day=3,
            home_origin_bias=4,
            shared_min=1,
            shared_max=6,
            expire_days=3,
            ladder_step_hours=2,
        )
        body["journal"] = {
            "journal_query_limit": 15,
            "journal_limit_max": 2,
            "journal_limit": 9,
            "journal_cap": 4,
        }
        body["sim_hour_seconds"] = 1800
        saved = client.post("/api/settings", json=body)
        assert saved.status_code == 200, saved.text
        assert saved.json()["movement"]["speed_kmh"] == 480

        scenario = session.engine.scenario
        assert scenario.speed_kmh == 480
        assert scenario.load_unload_hours == 3
        assert scenario.find_company("ТК1").empty_cost_rub_per_km == 60
        assert scenario.day_start.strftime("%H:%M") == "07:00"
        assert scenario.day_end.strftime("%H:%M") == "19:00"
        assert scenario.dialog_cutoff_min == 30
        assert scenario.policy.open_dialogs_max == 7
        assert scenario.policy.start_trucks == "home"
        assert all(
            company.policy.open_dialogs_max == 7 and company.policy.start_trucks == "home"
            for company in scenario.companies
        )
        assert scenario.cargo.carrier_per_day == 2.5
        assert scenario.cargo.forwarder_per_day == 0.5
        assert scenario.cargo.shared_per_day == 3
        assert "home_origin_bias" not in saved.json()["cargo"]
        assert (scenario.cargo.shared_min, scenario.cargo.shared_max) == (1, 6)
        assert scenario.cargo.expire_days == 3
        assert scenario.cargo.ladder_step_hours == 2
        assert session.sim.generator.scenario is scenario
        assert session.sim.bus.dialog_limit == 7
        assert session.pulse.window == timedelta(seconds=1800)
        assert session.system.journal_query_limit == 15
        assert len(session.journal) == 4
        rates = {stream.salt: stream.per_day for stream in session.sim.generator._streams}
        assert rates["shared"] == 3
        assert rates["ТК1"] == 2.5
        assert rates["Эксп1"] == 0.5
        assert [(stream.salt, stream.next_at) for stream in session.sim.generator._streams] == streams_before
        assert {truck_id: truck.city for truck_id, truck in session.engine.trucks.items()} == cities_before
        clock = client.get("/api/state").json()["clock"]
        assert clock["day_start"] == "07:00"
        assert clock["day_end"] == "19:00"
        assert clock["dialog_cutoff_min"] == 30
        assert clock["accel"] == 60
        assert client.get("/api/state").json()["journal_query_limit"] == 15
        assert len(client.get("/api/events").json()) == 2
        assert len(client.get("/api/events", params={"limit": 50}).json()) == 2
        company = client.get("/api/companies/ТК1").json()
        assert "events" not in company
        assert "dialogs" not in company and "deals" in company
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["movement"]["speed_kmh"] == 480
        assert stored["policy"]["start_trucks"] == "home"
        assert scenario_path().read_bytes() == toml_bytes

        broken = client.post("/api/settings", content=b"{", headers={"content-type": "application/json"})
        assert broken.status_code == 422
        assert "JSON" in broken.json()["detail"]
        assert path.read_text(encoding="utf-8") == json.dumps(stored, ensure_ascii=False, indent=2) + "\n"
        assert session.engine.scenario.speed_kmh == 480

        denied = client.post(
            "/api/settings",
            json={**body, "day": {"start": "09:00", "end": "09:00", "dialog_cutoff_min": 20}},
        )
        assert denied.status_code == 422
        assert "длина дня" in denied.json()["detail"]
        assert path.read_text(encoding="utf-8") == json.dumps(stored, ensure_ascii=False, indent=2) + "\n"

        flagged = json.loads(json.dumps(body))
        flagged["movement"]["speed_kmh"] = True
        boolean = client.post("/api/settings", json=flagged)
        assert boolean.status_code == 422
        assert "Скорость, км/ч" in boolean.json()["detail"]
        assert path.read_text(encoding="utf-8") == json.dumps(stored, ensure_ascii=False, indent=2) + "\n"

        wide = json.loads(json.dumps(body))
        wide["cargo"]["shared_max"] = 7
        too_wide = client.post("/api/settings", json=wide)
        assert too_wide.status_code == 422
        assert "Общий лот" in too_wide.json()["detail"]

        client.app.state.session.reset()
        assert client.app.state.session.engine.scenario.speed_kmh == 480
        assert {truck_id: truck.city for truck_id, truck in client.app.state.session.engine.trucks.items()} == homes

    fresh = LiveSession(tmp_path / "other.sqlite", seed=9, settings_path=path)
    try:
        assert fresh.engine.scenario.speed_kmh == 480
        assert fresh.engine.scenario.policy.start_trucks == "home"
        assert fresh.pulse.window == timedelta(seconds=1800)
        assert fresh.system.journal_cap == 4
        assert fresh.sim.generator.scenario.cargo.ladder_step_hours == 2
    finally:
        fresh.close()
    assert scenario_path().read_bytes() == toml_bytes
    assert (local_path.read_bytes() if local_path.exists() else None) == local_bytes


def test_default_speed_follows_only_while_it_is_still_the_default(tmp_path: Path) -> None:
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "speed.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        session = client.app.state.session
        body = client.get("/api/settings").json()
        body["speed"]["default_local"] = 1200
        assert client.post("/api/settings", json=body).status_code == 200
        assert session.engine.clock.accel == 1200
        assert session.engine.scenario.speed.default_local == 1200
        session.set_speed(600)
        body["speed"]["default_local"] = 60
        assert client.post("/api/settings", json=body).status_code == 200
        assert session.engine.clock.accel == 600
        assert session.engine.scenario.speed.default_local == 60
        body["speed"]["default_local"] = 3600
        local_only = client.post("/api/settings", json=body)
        assert local_only.status_code == 200
        assert session.engine.clock.accel == 600
        assert session.engine.scenario.speed.default_local == 3600


def test_invalid_settings_do_not_create_a_file(tmp_path: Path) -> None:
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "bad.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        broken = client.post("/api/settings", content=b"[]", headers={"content-type": "application/json"})
        assert broken.status_code == 422
        assert broken.json()["detail"]
        odd = client.post("/api/settings", json={"speed": {"default_local": 12}})
        assert odd.status_code == 422
        assert not path.exists()
        assert scenario_path().read_bytes()


def test_legacy_system_empty_cost_keys_are_ignored(tmp_path: Path) -> None:
    """Старые movement.empty_cost_* в system_settings.json больше не читаются; порожний — у ТК."""
    scenario = load_scenario()
    body = SystemSettings.from_scenario(scenario).to_dict()
    movement = body["movement"]
    del movement["load_unload_hours"]
    movement["empty_cost_rub_per_km"] = 40
    movement["empty_cost_factor"] = 0.8
    path = tmp_path / "system_settings.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    loaded = load_system_settings(scenario, path)
    assert not hasattr(loaded, "empty_cost_rub_per_km")
    assert loaded.load_unload_hours == 2
    assert "empty_cost_rub_per_km" not in loaded.to_dict()["movement"]
    applied = apply_system_settings(scenario, loaded)
    assert applied.find_company("ТК1").empty_cost_rub_per_km == 60
    assert applied.find_company("ТК2").empty_cost_rub_per_km == 61.6
    assert applied.find_company("ТК3").empty_cost_rub_per_km == 63.2


def _born(scenario: Scenario, seed: int, days: int = 20):
    generator = CargoGenerator(scenario, seed, GapRateProvider(), scenario.clock_start)
    return generator, generator.pop_due(scenario.clock_start + timedelta(days=days))


def test_zero_daily_cargo_rate_saves_for_one_category_and_for_all(tmp_path: Path) -> None:
    """0 в любой категории сохраняется как 0 и эту категорию молчит. Остальные не сдвигаются."""
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "zero-cargo.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        page = client.get("/settings").text
        for field_id in ("carrier-per-day", "forwarder-per-day", "shared-per-day"):
            tag = re.search(rf'<input id="{field_id}"[^>]*>', page)
            assert tag is not None
            assert re.search(r'\bmin="0"(?!\d)', tag.group(0))
            assert "required" in tag.group(0)

        session = client.app.state.session
        carriers = {company.company_id for company in session.engine.scenario.companies if company.kind == "carrier"}
        forwarders = {
            company.company_id for company in session.engine.scenario.companies if company.kind == "forwarder"
        }
        before = {stream.salt: stream.next_at for stream in session.sim.generator._streams}

        body = client.get("/api/settings").json()
        body["cargo"]["carrier_per_day"] = 0
        saved = client.post("/api/settings", json=body)
        assert saved.status_code == 200, saved.text
        cargo = saved.json()["cargo"]
        assert cargo["carrier_per_day"] == 0
        assert cargo["forwarder_per_day"] == 3
        assert cargo["shared_per_day"] == 4
        assert session.engine.scenario.cargo.carrier_per_day == 0
        for stream in session.sim.generator._streams:
            if stream.salt in carriers:
                assert stream.per_day == 0
                assert stream.next_at is None
            else:
                assert stream.next_at == before[stream.salt]
                assert stream.per_day > 0

        _generator, born = _born(session.engine.scenario, seed=4)
        assert born
        assert all(cargo_item.owner_company_id not in carriers for cargo_item in born)
        assert any(cargo_item.shared for cargo_item in born)
        assert any(cargo_item.owner_company_id in forwarders for cargo_item in born)

        body["cargo"]["forwarder_per_day"] = 0
        body["cargo"]["shared_per_day"] = 0
        silent = client.post("/api/settings", json=body)
        assert silent.status_code == 200, silent.text
        stored_cargo = silent.json()["cargo"]
        assert (
            stored_cargo["carrier_per_day"] == stored_cargo["forwarder_per_day"] == stored_cargo["shared_per_day"] == 0
        )
        on_disk = json.loads(path.read_text(encoding="utf-8"))["cargo"]
        assert on_disk["carrier_per_day"] == on_disk["forwarder_per_day"] == on_disk["shared_per_day"] == 0
        assert session.sim.generator.next_at() is None
        assert session.sim.generator.pop_due(session.engine.clock.now + timedelta(days=30)) == []

        denied = json.loads(json.dumps(body))
        denied["cargo"]["shared_per_day"] = -0.5
        rejected = client.post("/api/settings", json=denied)
        assert rejected.status_code == 422
        assert "Общих лотов в сутки" in rejected.json()["detail"]
        assert session.engine.scenario.cargo.shared_per_day == 0

        body["cargo"]["forwarder_per_day"] = 3
        resumed = client.post("/api/settings", json=body)
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["cargo"]["forwarder_per_day"] == 3
        assert resumed.json()["cargo"]["carrier_per_day"] == 0
        assert resumed.json()["cargo"]["shared_per_day"] == 0
        for stream in session.sim.generator._streams:
            if stream.salt in forwarders:
                assert stream.per_day == 3
                assert stream.next_at is not None
            else:
                assert stream.per_day == 0
                assert stream.next_at is None
        horizon = session.engine.clock.now + timedelta(days=20)
        again = session.sim.generator.pop_due(horizon)
        assert again
        assert all(cargo_item.owner_company_id in forwarders for cargo_item in again)

    fresh = LiveSession(tmp_path / "zero-again.sqlite", seed=9, settings_path=path)
    try:
        assert fresh.system.carrier_per_day == 0
        assert fresh.system.forwarder_per_day == 3
        assert fresh.system.shared_per_day == 0
        assert fresh.engine.scenario.cargo.carrier_per_day == 0
        assert fresh.sim.generator.next_at() is not None
        carriers = {company.company_id for company in fresh.engine.scenario.companies if company.kind == "carrier"}
        silent = [
            stream for stream in fresh.sim.generator._streams if stream.salt in carriers or stream.salt == "shared"
        ]
        assert silent and all(stream.next_at is None and stream.per_day == 0 for stream in silent)
    finally:
        fresh.close()


def test_all_zero_cargo_rates_keep_the_clock_moving(scenario: Scenario, tmp_path: Path) -> None:
    tuned = replace(
        scenario,
        cargo=replace(scenario.cargo, carrier_per_day=0, forwarder_per_day=0, shared_per_day=0),
    )
    engine = WorldEngine(tuned, seed=2, db_path=tmp_path / "silent.sqlite")
    try:
        sim = WorldSim(engine, GapRateProvider(), seed=2)
        assert sim.generator.next_at() is None
        sim.run_until(tuned.clock_start + timedelta(days=3))
        assert sim.cargos == {}
        assert engine.clock.now > tuned.clock_start
    finally:
        engine.close()
