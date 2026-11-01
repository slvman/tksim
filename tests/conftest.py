from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tksim.scenario import Scenario, load_scenario
from tksim.world.engine import WorldEngine


def home_start(scenario: Scenario) -> Scenario:
    """Сценарий, где машины стартуют в доме своей ТК: тестам логики нужна известная расстановка."""
    return replace(scenario, policy=replace(scenario.policy, start_trucks="home"))


@pytest.fixture(scope="session")
def scenario() -> Scenario:
    return home_start(load_scenario())


@pytest.fixture
def engine(scenario: Scenario, tmp_path: Path) -> WorldEngine:
    world = WorldEngine(scenario, seed=7, db_path=tmp_path / "sim.sqlite")
    yield world
    world.close()
