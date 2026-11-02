from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tksim.scenario import Scenario, load_scenario
from tksim.world.engine import WorldEngine

# Логические тесты держат цену груза около 10 000 ₽ на Москве—Казани (820 км).
# Боевые 75/77/79 ₽/км туда не подставляются: иначе порог уезжает к ~68 000 ₽.
LOGIC_RUB_PER_KM = 10_000 / 820


def home_start(scenario: Scenario) -> Scenario:
    """Машины в доме ТК; у ТК в тестах логики одна ₽/км, Москва—Казань стоит 10 000 ₽."""
    companies = tuple(
        replace(company, cost_rub_per_km=LOGIC_RUB_PER_KM) if company.kind == "carrier" else company
        for company in scenario.companies
    )
    return replace(scenario, policy=replace(scenario.policy, start_trucks="home"), companies=companies)


@pytest.fixture(scope="session")
def scenario() -> Scenario:
    return home_start(load_scenario())


@pytest.fixture
def engine(scenario: Scenario, tmp_path: Path) -> WorldEngine:
    world = WorldEngine(scenario, seed=7, db_path=tmp_path / "sim.sqlite")
    yield world
    world.close()
