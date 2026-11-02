"""Себестоимость — cost_factor той ТК, которая везёт, а не общий коэффициент сценария."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from test_phase1_sim import _cargo, _offer
from tksim.cargo.ladder import Ladder
from tksim.rates.provider import GapRateProvider
from tksim.scenario import ScenarioError, load_scenario, scenario_path
from tksim.sim.runner import WorldSim
from tksim.world.engine import WorldEngine


def test_committed_scenario_gives_every_company_cost_factor_085() -> None:
    scenario = load_scenario()
    text = scenario.path.read_text(encoding="utf-8")
    assert not hasattr(scenario.policy, "cost_factor")
    assert text.count("cost_factor = 0.85") == 6
    assert "cost_factor = 1.0" not in text
    assert [company.kind for company in scenario.companies].count("carrier") == 3
    assert [company.kind for company in scenario.companies].count("forwarder") == 3
    assert {company.cost_factor for company in scenario.companies} == {0.85}


def test_cost_factor_is_required_positive_and_not_clamped(tmp_path: Path) -> None:
    source = scenario_path().read_text(encoding="utf-8")

    missing = tmp_path / "missing.toml"
    missing.write_text(source.replace("cost_factor = 0.85\n", "", 1), encoding="utf-8")
    with pytest.raises(ScenarioError, match=r"cost_factor is missing"):
        load_scenario(missing)

    for index, bad in enumerate(("0", "-0.1", "true", '"0.85"')):
        path = tmp_path / f"bad-{index}.toml"
        path.write_text(source.replace("cost_factor = 0.85", f"cost_factor = {bad}", 1), encoding="utf-8")
        with pytest.raises(ScenarioError, match=r"cost_factor"):
            load_scenario(path)

    varied = source.replace(
        'id = "ТК1"\nkind = "carrier"\nname = "ТК1"\ncolor = "#F58518"\nhome = "msk"\ncost_factor = 0.85',
        'id = "ТК1"\nkind = "carrier"\nname = "ТК1"\ncolor = "#F58518"\nhome = "msk"\ncost_factor = 0.5',
    )
    varied = varied.replace(
        'id = "ТК2"\nkind = "carrier"\nname = "ТК2"\ncolor = "#E45756"\nhome = "vlg"\ncost_factor = 0.85',
        'id = "ТК2"\nkind = "carrier"\nname = "ТК2"\ncolor = "#E45756"\nhome = "vlg"\ncost_factor = 1.2',
    )
    varied = varied.replace("[policy]\n", "[policy]\ncost_factor = 1.0\n", 1)
    path = tmp_path / "varied.toml"
    path.write_text(varied, encoding="utf-8")
    loaded = load_scenario(path)
    by_id = {company.company_id: company.cost_factor for company in loaded.companies}
    assert by_id == {
        "Эксп1": 0.85,
        "ТК1": 0.5,
        "Эксп2": 0.85,
        "ТК2": 1.2,
        "Эксп3": 0.85,
        "ТК3": 0.85,
    }
    assert not hasattr(loaded.policy, "cost_factor")


def test_two_carriers_cost_and_counter_the_same_cargo_by_their_own_factor(tmp_path: Path) -> None:
    scenario = load_scenario()
    factors = {"ТК1": 0.8, "ТК2": 1.0, "Эксп1": 0.5}
    companies = tuple(
        replace(company, cost_factor=factors.get(company.company_id, company.cost_factor))
        for company in scenario.companies
    )
    scenario = replace(scenario, companies=companies, policy=replace(scenario.policy, start_trucks="home"))
    engine = WorldEngine(scenario, seed=3, db_path=tmp_path / "cost.sqlite")
    try:
        sim = WorldSim(engine, GapRateProvider(), seed=3)
        now = engine.clock.now
        cargo = _cargo(now, load_to=now + timedelta(days=6))
        sim.add_cargo(cargo)

        # Эксп1 с коэффициентом 0,5 владеет грузом, но себестоимость считает ТК-перевозчик.
        assert sim._cost(cargo, "ТК1") == 8_000
        assert sim._cost(cargo, "ТК2") == 10_000
        sim._on_offer("ТК1", _offer(cargo, "low-1", "ТК1", 1_000), None)
        sim._on_offer("ТК2", _offer(cargo, "low-2", "ТК2", 1_000), None)
        assert sim.offers["low-1"].reason == "low_rate"
        assert sim.offers["low-2"].reason == "low_rate"
        assert sim.offers["low-1"].counter_rate_rub == 8_800
        assert sim.offers["low-2"].counter_rate_rub == 11_000

        own = _cargo(
            now,
            cargo_id="C-OWN",
            owner_company_id="ТК1",
            visibility=("ТК1",),
            price_rub=9_000.0,
            ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=9_000, ceiling_rub=9_000),
        )
        sim.add_cargo(own)
        assert sim._cost(own, "ТК1") == 8_000
        assert sim._cost(own, "ТК2") == 10_000
        assert sim._own_and_shared()
        deal = sim.deals[own.cargo_id]
        assert (deal.kind, deal.carrier_id, deal.customer_price_rub) == ("own_fleet", "ТК1", 9_000.0)
        assert sim.deal_money(own.cargo_id)[0]["cost_rub"] == 8_000
        assert sim.deal_money(own.cargo_id)[0]["profit_rub"] == 1_000
    finally:
        engine.close()
