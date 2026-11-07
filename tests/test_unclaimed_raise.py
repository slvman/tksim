"""Процент автоповышения цены, пока груз не взяли, и потолок этого повышения."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.cargo.ladder import (
    DEFAULT_UNCLAIMED_RAISE_MAX_CARRIER_PCT,
    DEFAULT_UNCLAIMED_RAISE_MAX_GROUP_PCT,
    DEFAULT_UNCLAIMED_RAISE_PCT,
    FIXED_STEP_PCT,
    make_ladder,
    raise_ceiling_rub,
    raise_step_pct,
    unclaimed_max_raise_pct,
)
from tksim.cargo.model import Cargo
from tksim.rates.provider import GapRateProvider
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.web.session import LiveSession
from tksim.world.engine import WorldEngine


def test_defaults_match_the_previous_constants() -> None:
    assert DEFAULT_UNCLAIMED_RAISE_PCT == FIXED_STEP_PCT == 5
    assert DEFAULT_UNCLAIMED_RAISE_MAX_CARRIER_PCT == 20
    assert DEFAULT_UNCLAIMED_RAISE_MAX_GROUP_PCT == 40
    assert unclaimed_max_raise_pct(shared=False, owner_kind="carrier", carrier_pct=20, group_pct=40) == 20
    assert unclaimed_max_raise_pct(shared=False, owner_kind="forwarder", carrier_pct=20, group_pct=40) == 40
    assert unclaimed_max_raise_pct(shared=True, owner_kind="carrier", carrier_pct=20, group_pct=40) == 40
    assert unclaimed_max_raise_pct(shared=False, owner_kind=None, carrier_pct=20, group_pct=40) == 40
    former = make_ladder(10_000, 5)
    band = make_ladder(10_000, 2.5)
    flat = make_ladder(10_000, 0)
    assert raise_ceiling_rub(former.average_rub, 40) == former.ceiling_rub
    assert raise_step_pct(5, 5) == 5
    assert raise_step_pct(2.5, 5) == 2.5
    assert raise_step_pct(0, 5) == 0
    assert former.price_after(1) - former.start_rub == 500
    assert band.price_after(1) - band.start_rub == 250
    assert flat.price_after(1) == flat.start_rub
    # Бывшие 5 % становятся введённым процентом средней.
    assert raise_step_pct(5, 8) == 8
    assert former.price_after(1, step_pct=8) - former.start_rub == 800
    assert raise_step_pct(2, 10) == 4
    assert raise_step_pct(5, 0) == 0


def _cargo(
    now,
    ladder,
    cargo_id: str,
    *,
    state: str = "new",
    owner: str | None = "Эксп1",
    shared: bool = False,
    visibility: tuple[str, ...] | None = None,
) -> Cargo:
    if visibility is None:
        visibility = (owner,) if owner is not None else ("ТК1",)
    return Cargo(
        cargo_id=cargo_id,
        owner_company_id=owner,
        visibility=visibility,
        shared=shared,
        channel="private",
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        weight_t=20.0,
        body_type="tent",
        created_at=now,
        price_rub=ladder.start_rub,
        source="average_prices",
        vat_basis="without_vat",
        demo=True,
        ladder=ladder,
        state=state,
    )


def _sim(engine: WorldEngine) -> WorldSim:
    return WorldSim(engine, GapRateProvider(), seed=1)


def _set(engine: WorldEngine, **cargo) -> None:
    engine.scenario = replace(engine.scenario, cargo=replace(engine.scenario.cargo, **cargo))


def test_default_percent_keeps_the_previous_ruble_step(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    ladders = {5: make_ladder(10_000, 5), 2.5: make_ladder(10_000, 2.5), 0: make_ladder(10_000, 0)}
    cargos = {pct: _cargo(now, ladder, f"C-{pct}") for pct, ladder in ladders.items()}
    sim.cargos.update(cargos)
    engine.clock.jump_to(now + timedelta(hours=1))
    sim._refresh()
    for pct, ladder in ladders.items():
        assert cargos[pct].price_rub == ladder.price_after(1)


def test_changed_percent_changes_the_next_step_by_that_amount(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=8)
    sim = _sim(engine)
    now = engine.clock.now
    former = make_ladder(10_000, 5)
    narrow = make_ladder(10_000, 2)
    open_cargo = _cargo(now, former, "C-OPEN")
    band = _cargo(now, narrow, "C-BAND")
    taken = _cargo(now, former, "C-TAKEN", state="assigned")
    sim.cargos.update({cargo.cargo_id: cargo for cargo in (open_cargo, band, taken)})
    engine.clock.jump_to(now + timedelta(hours=1))
    sim._refresh()
    assert open_cargo.price_rub == former.start_rub + 10_000 * 8 / 100
    assert band.price_rub == narrow.start_rub + 10_000 * 2 * 8 / 5 / 100
    assert taken.price_rub == former.start_rub


def test_assigned_cargo_does_not_rise_further(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=8, unclaimed_raise_max_carrier_pct=80, unclaimed_raise_max_group_pct=80)
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)
    cargo = _cargo(now, ladder, "C-LIVE")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=1))
    sim._refresh()
    risen = cargo.price_rub
    assert risen == ladder.start_rub + 800
    cargo.state = "assigned"
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert cargo.price_rub == risen


def test_zero_percent_does_not_raise(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=0)
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)
    cargo = _cargo(now, ladder, "C-FLAT")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert cargo.price_rub == ladder.start_rub


def test_max_percent_caps_the_unclaimed_price(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=20, unclaimed_raise_max_carrier_pct=50, unclaimed_raise_max_group_pct=10)
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)
    cargo = _cargo(now, ladder, "C-CAP")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=1))
    sim._refresh()
    assert cargo.price_rub == raise_ceiling_rub(10_000, 10)
    assert cargo.price_rub == 11_000


def test_lower_max_does_not_cut_a_price_that_already_rose(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)
    cargo = _cargo(now, ladder, "C-KEEP")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=2))
    sim._refresh()
    assert cargo.price_rub == ladder.start_rub + 1_000
    _set(engine, unclaimed_raise_max_group_pct=0)
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert cargo.price_rub == ladder.start_rub + 1_000


def test_live_percent_changes_preserve_prices_and_journal(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "history.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        now = session.engine.clock.now
        cargo = _cargo(now, make_ladder(10_000, 5), "C-HISTORY")
        session.sim.add_cargo(cargo)
        settings = client.get("/api/settings").json()
        # Higher/lower steps, a disabled interval and resuming the original step.
        for hour, pct, expected in [
            (2, 5, 10_500), (3, 8, 11_300), (5, 0, 11_300), (6, 2, 11_500), (7, 5, 12_000)
        ]:
            previous = cargo.price_rub
            settings["cargo"]["unclaimed_raise_pct"] = pct
            saved = client.post("/api/settings", json=settings)
            assert saved.status_code == 200, saved.text
            session.sim._refresh()
            assert cargo.price_rub == previous
            session.engine.clock.jump_to(now + timedelta(hours=hour))
            session.sim._refresh()
            session._capture()  # Publishing clears sim.price_raises; it cannot hold the baseline.
            assert cargo.price_rub == expected
            session.sim._refresh()
            assert not session.sim.price_raises

        rows = [
            row
            for row in session.journal
            if row["detail"].get("cargo_id") == cargo.cargo_id and "previous_price_rub" in row["detail"]
        ]
        assert [
            (row["sim_at"], row["detail"]["previous_price_rub"], row["detail"]["price_rub"]) for row in rows
        ] == [
            ((now + timedelta(hours=hour)).isoformat(), before, after)
            for hour, before, after in [
                (1, 9500, 10_000), (2, 10_000, 10_500), (3, 10_500, 11_300),
                (6, 11_300, 11_500), (7, 11_500, 12_000)
            ]
        ]
        assert cargo.updated_at == now + timedelta(hours=7)


def test_raising_a_cap_does_not_replay_elapsed_steps(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_max_group_pct=0)
    sim = _sim(engine)
    now = engine.clock.now
    cargo = _cargo(now, make_ladder(10_000, 5), "C-CAP-HISTORY")
    sim.add_cargo(cargo)
    engine.clock.jump_to(now + timedelta(hours=4))
    sim._refresh()
    assert cargo.price_rub == 10_000
    sim.price_raises.clear()
    _set(engine, unclaimed_raise_max_group_pct=40)
    engine.clock.jump_to(now + timedelta(hours=5))
    sim._refresh()
    assert cargo.price_rub == 10_500
    assert [(row.previous_rub, row.price_rub, row.sim_at) for row in sim.price_raises] == [
        (10_000, 10_500, now + timedelta(hours=5))
    ]


@pytest.mark.parametrize("batched", [False, True])
def test_fractional_steps_keep_original_rounding(engine: WorldEngine, batched: bool) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_001, 2.345)
    cargo = _cargo(now, ladder, "C-FRACTIONAL")
    sim.add_cargo(cargo)
    for hour in ([8] if batched else range(1, 9)):
        engine.clock.jump_to(now + timedelta(hours=hour))
        sim._refresh()
        assert cargo.price_rub == ladder.price_after(hour)
    assert [(row.previous_rub, row.price_rub) for row in sim.price_raises] == [
        (ladder.price_after(hour - 1), ladder.price_after(hour)) for hour in range(1, 9)
    ]


@pytest.mark.parametrize("old_interval,new_interval", [(1, 2), (2, 1)])
def test_live_interval_change_rebases_processed_steps(engine: WorldEngine, old_interval: int, new_interval: int) -> None:
    _set(engine, ladder_step_hours=old_interval)
    sim = _sim(engine)
    now = engine.clock.now
    cargo = _cargo(now, make_ladder(10_000, 5), "C-INTERVAL")
    sim.add_cargo(cargo)
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    previous = cargo.price_rub
    sim.price_raises.clear()
    _set(engine, ladder_step_hours=new_interval)
    assert sim._next_price_at() == now + timedelta(hours=4)
    sim._refresh()
    assert cargo.price_rub == previous
    assert not sim.price_raises
    engine.clock.jump_to(now + timedelta(hours=4))
    sim._refresh()
    assert cargo.price_rub == previous + 500
    assert [(row.previous_rub, row.price_rub, row.sim_at) for row in sim.price_raises] == [
        (previous, previous + 500, now + timedelta(hours=4))
    ]


def test_saved_percent_is_system_wide_and_negative_is_not_stored(tmp_path: Path) -> None:
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "raise.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        body = client.get("/api/settings").json()
        assert body["cargo"]["unclaimed_raise_pct"] == 5
        assert body["cargo"]["unclaimed_raise_max_carrier_pct"] == 20
        assert body["cargo"]["unclaimed_raise_max_group_pct"] == 40
        session = client.app.state.session
        labels = {
            "unclaimed_raise_pct": "не взяли",
            "unclaimed_raise_max_carrier_pct": "прямой груз ТК",
            "unclaimed_raise_max_group_pct": "экспедитор или группа",
        }
        for key, label in labels.items():
            broken = json.loads(json.dumps(body))
            broken["cargo"][key] = -1
            denied = client.post("/api/settings", json=broken)
            assert denied.status_code == 422
            assert label in denied.json()["detail"]
            assert not path.exists()
            assert session.engine.scenario.cargo.unclaimed_raise_pct == 5
            assert session.engine.scenario.cargo.unclaimed_raise_max_carrier_pct == 20
            assert session.engine.scenario.cargo.unclaimed_raise_max_group_pct == 40
        body["cargo"]["unclaimed_raise_pct"] = 8
        body["cargo"]["unclaimed_raise_max_carrier_pct"] = 12
        body["cargo"]["unclaimed_raise_max_group_pct"] = 25
        saved = client.post("/api/settings", json=body)
        assert saved.status_code == 200, saved.text
        assert saved.json()["cargo"]["unclaimed_raise_pct"] == 8
        assert saved.json()["cargo"]["unclaimed_raise_max_carrier_pct"] == 12
        assert saved.json()["cargo"]["unclaimed_raise_max_group_pct"] == 25
        assert session.engine.scenario.cargo.unclaimed_raise_pct == 8
        assert session.engine.scenario.cargo.unclaimed_raise_max_carrier_pct == 12
        assert session.engine.scenario.cargo.unclaimed_raise_max_group_pct == 25
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["cargo"]["unclaimed_raise_pct"] == 8
        assert stored["cargo"]["unclaimed_raise_max_carrier_pct"] == 12
        assert stored["cargo"]["unclaimed_raise_max_group_pct"] == 25
        now = session.engine.clock.now
        ladder = make_ladder(10_000, 5)
        cargo = _cargo(now, ladder, "C-API")
        session.sim.cargos[cargo.cargo_id] = cargo
        session.engine.clock.jump_to(now + timedelta(hours=1))
        session.sim._refresh()
        assert cargo.price_rub == ladder.start_rub + 800

        page = client.get("/settings").text
        cargo_html = page[page.index('id="sec-cargo"') : page.index('id="sec-dialogs"')]
        move_html = page[page.index('id="sec-move"') : page.index('id="sec-cargo"')]
        assert "Повышение за шаг, пока груз не взяли" in cargo_html
        assert "Максимум, прямой груз ТК" in cargo_html
        assert "Максимум, экспедитор или группа" in cargo_html
        assert "unclaimed_raise_pct" not in move_html
        assert "unclaimed_raise_max_carrier_pct" not in move_html
        assert "unclaimed_raise_max_group_pct" not in move_html
        for key in body["movement"]:
            assert f'data-key="movement.{key}"' in move_html
        for field_id in ("unclaimed-raise", "unclaimed-raise-max-carrier", "unclaimed-raise-max-group"):
            tag = re.search(rf'<input id="{field_id}"[^>]*>', page)
            assert tag is not None
            assert 'min="0"' in tag.group(0)
            assert "max=" not in tag.group(0)
        company = client.get("/company/ТК1/settings").text
        assert "unclaimed_raise_pct" not in company
        assert "unclaimed_raise_max_carrier_pct" not in company
        assert "unclaimed_raise_max_group_pct" not in company


def test_settings_file_without_the_keys_keeps_today(tmp_path: Path) -> None:
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "old.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        body = client.get("/api/settings").json()
    del body["cargo"]["unclaimed_raise_pct"]
    del body["cargo"]["unclaimed_raise_max_carrier_pct"]
    del body["cargo"]["unclaimed_raise_max_group_pct"]
    body["cargo"]["unclaimed_raise_max_pct"] = 99
    path.write_text(json.dumps(body), encoding="utf-8")
    fresh = LiveSession(tmp_path / "again.sqlite", seed=1, settings_path=path)
    try:
        assert fresh.engine.scenario.cargo.unclaimed_raise_pct == 5
        assert fresh.engine.scenario.cargo.unclaimed_raise_max_carrier_pct == 20
        assert fresh.engine.scenario.cargo.unclaimed_raise_max_group_pct == 40
    finally:
        fresh.close()


def test_direct_carrier_and_group_use_different_ceilings(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=40)
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)

    def place(suffix: str) -> tuple[Cargo, Cargo, Cargo]:
        direct = _cargo(now, ladder, f"C-TK-{suffix}", owner="ТК1")
        forwarder = _cargo(now, ladder, f"C-EXP-{suffix}", owner="Эксп1")
        lot = _cargo(
            now,
            ladder,
            f"C-LOT-{suffix}",
            owner="ТК1",
            shared=True,
            visibility=("ТК1", "Эксп1"),
        )
        sim.cargos.update({item.cargo_id: item for item in (direct, forwarder, lot)})
        return direct, forwarder, lot

    direct, forwarder, lot = place("a")
    engine.clock.jump_to(now + timedelta(hours=2))
    sim._refresh()
    assert direct.price_rub == raise_ceiling_rub(10_000, 20) == 12_000
    assert forwarder.price_rub == raise_ceiling_rub(10_000, 40) == 14_000
    assert lot.price_rub == 14_000

    _set(engine, unclaimed_raise_max_carrier_pct=10)
    direct_b, forwarder_b, lot_b = place("b")
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert direct.price_rub == 12_000
    assert direct_b.price_rub == 11_000
    assert forwarder_b.price_rub == 14_000
    assert lot_b.price_rub == 14_000

    _set(engine, unclaimed_raise_max_carrier_pct=20, unclaimed_raise_max_group_pct=15)
    direct_c, forwarder_c, lot_c = place("c")
    engine.clock.jump_to(now + timedelta(hours=4))
    sim._refresh()
    assert direct_c.price_rub == 12_000
    assert forwarder_c.price_rub == 11_500
    assert lot_c.price_rub == 11_500
    assert forwarder.price_rub == 14_000
    assert lot.price_rub == 14_000
    assert direct_b.price_rub == 12_000
