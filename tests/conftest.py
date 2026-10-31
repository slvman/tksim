from __future__ import annotations

from pathlib import Path

import pytest

from tksim.scenario import Scenario, load_scenario
from tksim.world.engine import WorldEngine


@pytest.fixture(scope="session")
def scenario() -> Scenario:
    return load_scenario()


@pytest.fixture
def engine(scenario: Scenario, tmp_path: Path) -> WorldEngine:
    world = WorldEngine(scenario, seed=7, db_path=tmp_path / "sim.sqlite")
    yield world
    world.close()
