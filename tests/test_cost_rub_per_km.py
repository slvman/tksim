"""Себестоимость — ₽/км той ТК, которая везёт, × километры плеча сценария."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from test_phase1_sim import _cargo, _offer
from tksim.agents.rules import minimum_rate
from tksim.cargo.ladder import Ladder
from tksim.money import rubles
from tksim.rates.provider import GapRateProvider
from tksim.scenario import ScenarioError, load_scenario, scenario_path
from tksim.sim.runner import WorldSim
from tksim.world.engine import WorldEngine

MSK_KZN_KM = 820


def test_committed_scenario_sets_carrier_rub_per_km() -> None:
    scenario = load_scenario()
    text = scenario.path.read_text(encoding="utf-8")
    assert "cost_factor" not in text.replace("empty_cost_factor", "")
    assert not hasattr(scenario.policy, "cost_factor")
    assert not hasattr(scenario.policy, "cost_rub_per_km")
    by_id = {company.company_id: company.cost_rub_per_km for company in scenario.companies}
    assert by_id == {
        "Эксп1": None,
        "ТК1": 75.0,
        "Эксп2": None,
        "ТК2": 77.0,
        "Эксп3": None,
        "ТК3": 79.0,
    }


def test_cost_rub_per_km_is_required_on_carriers_only(tmp_path: Path) -> None:
    source = scenario_path().read_text(encoding="utf-8")

    missing = tmp_path / "missing.toml"
    missing.write_text(source.replace("cost_rub_per_km = 75\n", "", 1), encoding="utf-8")
    with pytest.raises(ScenarioError, match=r"ТК1.cost_rub_per_km is missing"):
        load_scenario(missing)

    for index, bad in enumerate(("0", "-1", "true", '"75"')):
        path = tmp_path / f"bad-{index}.toml"
        path.write_text(source.replace("cost_rub_per_km = 75", f"cost_rub_per_km = {bad}", 1), encoding="utf-8")
        with pytest.raises(ScenarioError, match=r"cost_rub_per_km"):
            load_scenario(path)

    factor = tmp_path / "factor.toml"
    factor.write_text(source.replace("cost_rub_per_km = 75\n", "cost_factor = 0.85\n", 1), encoding="utf-8")
    with pytest.raises(ScenarioError, match=r"cost_factor is not used"):
        load_scenario(factor)

    forwarder = tmp_path / "forwarder.toml"
    forwarder.write_text(
        source.replace(
            'home = "msk"\nfixed_cost_rub_per_month = 600000\n\n[[company]]\nid = "ТК1"',
            'home = "msk"\nfixed_cost_rub_per_month = 600000\ncost_rub_per_km = 75\n\n[[company]]\nid = "ТК1"',
            1,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ScenarioError, match=r"Эксп1 is a forwarder"):
        load_scenario(forwarder)


def test_two_carriers_cost_the_same_lane_by_their_own_rub_per_km(tmp_path: Path) -> None:
    scenario = load_scenario()
    rates = {"ТК1": 75.0, "ТК2": 80.0}
    companies = tuple(
        replace(company, cost_rub_per_km=rates.get(company.company_id, company.cost_rub_per_km))
        for company in scenario.companies
    )
    scenario = replace(scenario, companies=companies, policy=replace(scenario.policy, start_trucks="home"))
    engine = WorldEngine(scenario, seed=3, db_path=tmp_path / "cost.sqlite")
    try:
        sim = WorldSim(engine, GapRateProvider(), seed=3)
        now = engine.clock.now
        cargo = _cargo(now, load_to=now + timedelta(days=6))
        sim.add_cargo(cargo)

        assert scenario.lane("msk", "kzn").km == MSK_KZN_KM
        assert sim._cost(cargo, "ТК1") == 75 * MSK_KZN_KM
        assert sim._cost(cargo, "ТК2") == 80 * MSK_KZN_KM
        assert sim._cost(cargo, "Эксп1") is None
        sim._on_offer("ТК1", _offer(cargo, "low-1", "ТК1", 1_000), None)
        sim._on_offer("ТК2", _offer(cargo, "low-2", "ТК2", 1_000), None)
        assert sim.offers["low-1"].reason == "low_rate"
        assert sim.offers["low-2"].reason == "low_rate"
        # ТК1 стоит в Москве: порожнего нет, выезд из дома, маржа 12.
        # ТК2 стоит в Волгограде: к Москве порожний подгон, плечо мимо дома, маржа 10.
        assert sim.offers["low-1"].counter_rate_rub == minimum_rate(75 * MSK_KZN_KM, 12)
        away = scenario.lane("vlg", "msk").km
        empty = sim._empty_cost("ТК2", away)
        assert empty == rubles(80 * scenario.empty_cost_factor * away)
        assert sim.offers["low-2"].counter_rate_rub == minimum_rate(80 * MSK_KZN_KM + empty, 10)

        price = 70_000.0
        own = _cargo(
            now,
            cargo_id="C-OWN",
            owner_company_id="ТК1",
            visibility=("ТК1",),
            price_rub=price,
            ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price),
        )
        sim.add_cargo(own)
        assert sim._own_and_shared()
        deal = sim.deals[own.cargo_id]
        assert (deal.kind, deal.carrier_id, deal.customer_price_rub) == ("own_fleet", "ТК1", price)
        assert sim.deal_money(own.cargo_id)[0]["cost_rub"] == 75 * MSK_KZN_KM
        assert sim.deal_money(own.cargo_id)[0]["profit_rub"] == int(price) - 75 * MSK_KZN_KM
    finally:
        engine.close()


def test_truck_margin_home_is_cheaper_idle_lowers_and_chain_raises(tmp_path: Path) -> None:
    """Домой дешевле выезда, простой снижает маржу, два рейса не домой поднимают её. Себестоимость ТК1 — 75 ₽/км."""
    scenario = replace(load_scenario(), policy=replace(load_scenario().policy, start_trucks="home"))
    engine = WorldEngine(scenario, seed=3, db_path=tmp_path / "margin.sqlite")
    try:
        sim = WorldSim(engine, GapRateProvider(), seed=3)
        now = engine.clock.now
        cost = 75 * MSK_KZN_KM
        leave = _cargo(now, cargo_id="C-LEAVE", load_to=now + timedelta(days=6))
        home = _cargo(
            now,
            cargo_id="C-HOME",
            origin="kzn",
            dest="msk",
            origin_city_id=80,
            dest_city_id=3611,
            load_to=now + timedelta(days=6),
        )
        sim.add_cargo(leave)
        sim.add_cargo(home)

        assert sim._cost(leave, "ТК1") == cost
        assert sim._cost(home, "ТК1") == cost
        # Домой машина должна стоять в Казани: иначе порожний из Москвы перебивает разницу маржи.
        fleet = [truck for truck in engine.trucks.values() if truck.company_id == "ТК1"]
        for truck in fleet:
            truck.city = "kzn"
        home_rate = sim._min_rate("ТК1", home)
        assert home_rate == minimum_rate(cost, 4)
        for truck in fleet:
            truck.city = "msk"
        leave_rate = sim._min_rate("ТК1", leave)
        assert leave_rate == minimum_rate(cost, 12)
        assert home_rate < leave_rate

        engine.advance_to(now + timedelta(hours=6))
        idle_rate = sim._min_rate("ТК1", leave)
        assert idle_rate == minimum_rate(cost, 10)
        assert idle_rate < leave_rate

        later = engine.clock.now
        for truck in engine.trucks.values():
            if truck.company_id != "ТК1":
                continue
            assert engine.assign(
                truck.truck_id,
                f"{truck.truck_id}-a",
                origin="msk",
                dest="kzn",
                window_from=later,
                window_to=later + timedelta(hours=1),
            ).ok
            assert engine.assign(
                truck.truck_id,
                f"{truck.truck_id}-b",
                origin="kzn",
                dest="sam",
                window_from=later + timedelta(hours=1),
                window_to=later + timedelta(hours=2),
            ).ok
        engine.advance_to(later + timedelta(hours=2))
        chained = sim._min_rate("ТК1", leave)
        # После Самары машина едет в Москву порожняком: маржа 18, плюс порожний километраж.
        deadhead = scenario.lane("sam", "msk").km
        trip = cost + sim._empty_cost("ТК1", deadhead)
        assert trip > cost
        assert chained == minimum_rate(trip, 18)
        assert chained > leave_rate
    finally:
        engine.close()
