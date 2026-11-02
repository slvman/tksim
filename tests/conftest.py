from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tksim.scenario import Scenario, load_scenario
from tksim.world.engine import WorldEngine


def home_start(scenario: Scenario) -> Scenario:
    """Машины в доме ТК; себестоимость в тестах логики равна средней (коэффициент 1).

    Боевой scenario.toml задаёт cost_factor 0,85 у каждой компании. Здесь коэффициент 1,
    чтобы пороги в рублях не зависели от этого числа.
    """
    companies = tuple(replace(company, cost_factor=1.0) for company in scenario.companies)
    return replace(scenario, policy=replace(scenario.policy, start_trucks="home"), companies=companies)


@pytest.fixture(scope="session")
def scenario() -> Scenario:
    return home_start(load_scenario())


@pytest.fixture
def engine(scenario: Scenario, tmp_path: Path) -> WorldEngine:
    world = WorldEngine(scenario, seed=7, db_path=tmp_path / "sim.sqlite")
    yield world
    world.close()
