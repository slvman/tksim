"""Порожний пробег: ₽/км этой ТК × километры, в пороге и в прибыли."""

from __future__ import annotations

from pathlib import Path

import pytest

from test_phase1_sim import _cargo
from tksim.agents.rules import minimum_rate
from tksim.money import rubles
from tksim.rates.provider import GapRateProvider
from tksim.scenario import ScenarioError, load_scenario, scenario_path
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.world.engine import WorldEngine


def test_scenario_empty_cost_is_per_carrier_from_point_eight_loaded() -> None:
    """Восстановлены абсолютные ₽/км эпохи 0,80 × гружёный: ТК1 60, ТК2 61.6, ТК3 63.2."""
    by_id = {
        company.company_id: company.empty_cost_rub_per_km for company in load_scenario().companies if company.kind == "carrier"
    }
    assert by_id == {"ТК1": 60, "ТК2": 61.6, "ТК3": 63.2}
    assert not hasattr(load_scenario(), "empty_cost_rub_per_km")


def test_empty_cost_rejects_negative_and_bool_and_allows_zero(tmp_path: Path) -> None:
    source = scenario_path().read_text(encoding="utf-8")
    for index, bad in enumerate(("-0.1", "true")):
        path = tmp_path / f"bad-{index}.toml"
        path.write_text(
            source.replace("empty_cost_rub_per_km = 60", f"empty_cost_rub_per_km = {bad}", 1),
            encoding="utf-8",
        )
        with pytest.raises(ScenarioError, match=r"empty_cost_rub_per_km"):
            load_scenario(path)
    zero = tmp_path / "zero.toml"
    zero.write_text(source.replace("empty_cost_rub_per_km = 60", "empty_cost_rub_per_km = 0", 1), encoding="utf-8")
    assert load_scenario(zero).find_company("ТК1").empty_cost_rub_per_km == 0


def test_empty_cost_is_required_on_carriers_only(tmp_path: Path) -> None:
    source = scenario_path().read_text(encoding="utf-8")
    missing = tmp_path / "missing.toml"
    missing.write_text(source.replace("empty_cost_rub_per_km = 60\n", "", 1), encoding="utf-8")
    with pytest.raises(ScenarioError, match=r"ТК1.empty_cost_rub_per_km is missing"):
        load_scenario(missing)
    forwarder = tmp_path / "fwd.toml"
    forwarder.write_text(
        source.replace(
            'home = "msk"\nfixed_cost_rub_per_month = 600000\n\n[[company]]\nid = "ТК1"',
            'home = "msk"\nfixed_cost_rub_per_month = 600000\nempty_cost_rub_per_km = 60\n\n[[company]]\nid = "ТК1"',
            1,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ScenarioError, match=r"Эксп1 is a forwarder and has no empty_cost_rub_per_km"):
        load_scenario(forwarder)


def test_trip_from_the_truck_city_has_no_empty_surcharge(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now)
    sim.add_cargo(cargo)
    truck = next(item for item in engine.trucks.values() if item.company_id == "ТК1")
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None and plan.deadhead_km == 0
    loaded = sim._cost(cargo, "ТК1")
    assert sim._empty_cost("ТК1", 0) == 0
    assert sim._trip_cost(cargo, "ТК1", 0) == loaded == 10_000
    assert sim._min_rate("ТК1", cargo) == minimum_rate(loaded, 12)


def test_trip_from_another_city_costs_exactly_the_empty_leg(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now)
    sim.add_cargo(cargo)
    fleet = [truck for truck in engine.trucks.values() if truck.company_id == "ТК1"]
    for truck in fleet:
        truck.city = "vlg"
    plan = plan_trip(engine, fleet[0], cargo)
    assert plan is not None
    km = engine.scenario.lane("vlg", cargo.origin).km
    assert plan.deadhead_km == km > 0
    empty = sim._empty_cost("ТК1", km)
    loaded = sim._cost(cargo, "ТК1")
    rate = engine.scenario.find_company("ТК1").empty_cost_rub_per_km
    assert empty == rubles(rate * km)
    assert sim._trip_cost(cargo, "ТК1", km) == loaded + empty
    assert sim._trip_cost(cargo, "ТК1", km) - sim._trip_cost(cargo, "ТК1", 0) == empty
    # Направление то же (выезд из Москвы), дороже ровно на порожний в пороге.
    assert sim._min_rate("ТК1", cargo) == minimum_rate(loaded + empty, 12)


def test_delivered_profit_deducts_the_booked_empty_leg(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    home = _cargo(now, cargo_id="C-HOME")
    away = _cargo(now, cargo_id="C-AWAY")
    sim.add_cargo(home)
    sim.add_cargo(away)
    trucks = [item for item in engine.trucks.values() if item.company_id == "ТК1"]
    home_plan = plan_trip(engine, trucks[0], home)
    assert home_plan is not None and home_plan.deadhead_km == 0
    assert sim._commit(home_plan, kind="carriage", customer="Эксп1", rate=12_000, offer_id=None)
    loaded = sim._cost(home, "ТК1")
    assert sim._run_cost(home, "ТК1") == loaded
    home_line = next(row for row in sim.deal_money(home.cargo_id) if row["cost_kind"] == "run_cost")
    assert home_line["cost_rub"] == loaded

    trucks[1].city = "vlg"
    away_plan = plan_trip(engine, trucks[1], away)
    assert away_plan is not None and away_plan.deadhead_km > 0
    assert sim._commit(away_plan, kind="carriage", customer="Эксп1", rate=40_000, offer_id=None)
    empty = sim._empty_cost("ТК1", away_plan.deadhead_km)
    assert sim._run_cost(away, "ТК1") == loaded + empty
    away_line = next(row for row in sim.deal_money(away.cargo_id) if row["cost_kind"] == "run_cost")
    assert away_line["cost_rub"] == loaded + empty
    assert away_line["profit_rub"] == 40_000 - (loaded + empty)
