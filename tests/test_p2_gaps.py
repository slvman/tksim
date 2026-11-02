"""Пробелы ревью: два прогона, устаревшее плечо круга, свой парк без убытка, случайный старт, начало окна."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from tksim.cargo.generator import window_start_days
from tksim.rates.provider import GapRateProvider
from tksim.rates.snapshot import open_default_provider
from tksim.scenario import load_scenario
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.world.engine import Binding, WorldEngine


def test_window_start_days_are_zero_one_two_three() -> None:
    assert window_start_days(0) == 0
    assert window_start_days(0.25) == 1
    assert window_start_days(0.5) == 2
    assert window_start_days(0.99) == 3
    assert window_start_days(1) == 3


def test_generated_window_starts_zero_to_three_days_after_the_cargo(tmp_path: Path) -> None:
    engine = WorldEngine(load_scenario(), seed=4, db_path=tmp_path / "windows.sqlite")
    try:
        sim = WorldSim(engine, open_default_provider(), seed=4)
        sim.run_until(engine.clock.start + timedelta(days=1))
    finally:
        engine.close()
    assert sim.cargos
    allowed = {timedelta(days=day) for day in (0, 1, 2, 3)}
    for cargo in sim.cargos.values():
        assert cargo.load_from - cargo.created_at in allowed
        assert cargo.load_to > cargo.load_from


def test_two_worlds_with_one_seed_match(tmp_path: Path) -> None:
    def trace(name: str) -> list[tuple]:
        engine = WorldEngine(load_scenario(), seed=4, db_path=tmp_path / name)
        try:
            sim = WorldSim(engine, open_default_provider(), seed=4)
            sim.run_until(engine.clock.start + timedelta(days=2))
            return sorted(
                (deal.cargo_id, deal.kind, deal.carrier_id, deal.truck_id, deal.carrier_rate_rub)
                for deal in sim.deals.values()
            )
        finally:
            engine.close()

    first = trace("a.sqlite")
    assert first
    assert trace("b.sqlite") == first


def test_finished_binding_is_not_a_round_partner(engine: WorldEngine) -> None:
    from test_phase1_sim import _cargo

    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    truck = engine.trucks["ТК1-1"]
    truck.bindings.append(Binding("C-OLD", "kzn", "msk", now - timedelta(days=2), now - timedelta(hours=1)))
    cargo = _cargo(now)
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    assert sim.carrier._round_partners("ТК1", cargo, truck, plan) == []


def test_own_fleet_does_not_haul_below_cost(engine: WorldEngine) -> None:
    from test_phase1_sim import _cargo

    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(
        engine.clock.now,
        cargo_id="C-CHEAP",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=1.0,
    )
    sim.add_cargo(cargo)
    assert sim._own_and_shared() is False
    assert "C-CHEAP" not in sim.deals


def test_random_start_is_not_every_truck_at_home(tmp_path: Path) -> None:
    scenario = load_scenario()
    assert scenario.policy.start_trucks == "random"
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "random.sqlite")
    try:
        homes = {company.company_id: company.home_city for company in scenario.companies}
        assert any(truck.city != homes[truck.company_id] for truck in engine.trucks.values())
        sim = WorldSim(engine, open_default_provider(), seed=4)
        sim.run_until(engine.clock.start + timedelta(days=2))
        assert sim.deals
    finally:
        engine.close()
