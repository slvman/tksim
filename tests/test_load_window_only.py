"""Срока доставки и окна погрузки нет: стоянка 2 ч на погрузке и 2 ч на выгрузке, до снятия груза."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from test_phase1_sim import _cargo
from tksim.cargo.ladder import Ladder
from tksim.cargo.model import Cargo
from tksim.rates.provider import FixtureRateProvider, GapRateProvider
from tksim.scenario import Scenario
from tksim.sim.planner import load_deadline, plan_trip
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.world.engine import WorldEngine
from tksim.world.movement import work_between

FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"


def _far_cargo(now) -> Cargo:
    return Cargo(
        cargo_id="C-FAR",
        owner_company_id="Эксп1",
        visibility=("Эксп1",),
        shared=False,
        channel="private",
        origin="kzn",
        dest="krd",
        origin_city_id=80,
        dest_city_id=120,
        weight_t=20.0,
        body_type="tent",
        created_at=now,
        price_rub=10_000.0,
        source="average_prices",
        vat_basis="without_vat",
        demo=True,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_000, ceiling_rub=14_000),
    )


def test_cargo_has_no_delivery_or_load_window() -> None:
    names = {field.name for field in dataclasses.fields(Cargo)}
    assert "deliver_by" not in names
    assert "load_from" not in names
    assert "load_to" not in names


def test_far_trip_dwells_two_hours_at_load_and_at_unload(engine: WorldEngine) -> None:
    """Один параметр — стоянка на каждой точке. Полный рейс добавляет 2 ч дважды."""
    cargo = _far_cargo(engine.clock.now)
    plan = plan_trip(engine, engine.trucks["ТК3-1"], cargo)
    assert plan is not None
    day = {"day_start": engine.scenario.day_start, "day_end": engine.scenario.day_end}
    assert work_between(plan.load_start, plan.load_end, **day) == 2 * 3600
    assert work_between(plan.arrive_dest, plan.unload_end, **day) == 2 * 3600
    assert plan.load_start <= load_deadline(engine, cargo)
    assert plan.unload_end - plan.load_start > timedelta(days=1)


def test_booked_trip_time_includes_both_dwells(engine: WorldEngine) -> None:
    """Длительность рейса и загрузка считают 2 ч погрузки и 2 ч выгрузки, пробег — нет."""
    sim = WorldSim(engine, GapRateProvider(), seed=1)
    cargo = _cargo(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",))
    sim.add_cargo(cargo)
    plan = plan_trip(engine, engine.trucks["ТК1-1"], cargo)
    assert plan is not None and plan.deadhead_km == 0
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    day = {"day_start": engine.scenario.day_start, "day_end": engine.scenario.day_end}
    travel = work_between(plan.load_end, plan.arrive_dest, **day)
    whole = work_between(plan.depart_at, plan.unload_end, **day)
    assert whole == 2 * 3600 + travel + 2 * 3600
    engine.advance_to(plan.unload_end)
    sim._refresh()
    loaded, deadhead, _span = sim.truck_time("ТК1-1", plan.unload_end)
    assert deadhead == 0
    assert loaded == whole


def test_truck_that_misses_expire_gets_no_plan(engine: WorldEngine) -> None:
    """Короткий срок снятия: машина из Москвы не успевает к Казани до снятия."""
    cargo = _far_cargo(engine.clock.now)
    engine.scenario = dataclasses.replace(
        engine.scenario,
        cargo=dataclasses.replace(engine.scenario.cargo, expire_days=1),
    )
    # 1 рабочий сутки — для дальнего плеча из Москвы мало.
    assert engine.trucks["ТК1-1"].city == "msk"
    assert plan_trip(engine, engine.trucks["ТК1-1"], cargo) is None


def test_offer_envelope_has_no_load_window(scenario: Scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "offers.sqlite")
    try:
        sim = WorldSim(engine, FixtureRateProvider.from_path(FIXTURE), seed=4)
        sim.run_until(scenario.clock_start + timedelta(days=1))
    finally:
        engine.close()
    offers = [
        message.envelope
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "offer"
    ]
    assert offers
    assert all(
        "deliver_by" not in envelope and "load_from" not in envelope and "load_to" not in envelope
        for envelope in offers
    )


def test_cargo_card_has_no_load_window(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(10)
        cargo_id = next(iter(client.app.state.session.sim.cargos))
        card = client.get(f"/api/cargos/{cargo_id}").json()
    assert "load_from" not in card and "load_to" not in card
    assert "deliver_by" not in card
