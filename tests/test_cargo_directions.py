"""Направление груза пропорционально месячной статистике и повторяется от seed."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import replace
from datetime import timedelta

from tksim.cargo.directions import load_cargo_directions
from tksim.cargo.generator import CargoGenerator
from tksim.cargo.model import Cargo
from tksim.rates.provider import GapRateProvider
from tksim.scenario import Scenario


def test_shipped_directions_match_the_nine_cities(scenario: Scenario) -> None:
    loaded = load_cargo_directions(scenario)
    codes = [city.sim_code for city in scenario.cities]
    assert loaded.skipped == ()
    assert set(loaded.pairs) == {(origin, dest) for origin in codes for dest in codes if origin != dest}
    assert sum(loaded.weights) == 224_210
    assert loaded.weight("vlg", "vrn") == 1829
    assert loaded.weight("vrn", "vlg") == 11253
    assert loaded.weight("msk", "krd") == 16617
    assert loaded.weight("krd", "msk") == 2634
    assert loaded.weight("yar", "vlg") == 59


def test_row_outside_the_scenario_is_skipped_and_that_city_has_weight_zero(scenario: Scenario) -> None:
    full = load_cargo_directions(scenario)
    cities = tuple(replace(city, name="Тестград") if city.sim_code == "yar" else city for city in scenario.cities)
    loaded = load_cargo_directions(replace(scenario, cities=cities))
    assert set(loaded.skipped) == {
        f"{scenario.city(origin).name} → {scenario.city(dest).name}"
        for origin, dest in full.pairs
        if origin == "yar" or dest == "yar"
    }
    assert loaded.weight("yar", "vlg") == 0
    assert loaded.weight("vlg", "yar") == 0
    assert loaded.weight("msk", "krd") == 16617
    assert all(origin != "yar" and dest != "yar" for origin, dest in loaded.pairs)


def test_direction_shares_follow_weights_and_the_same_seed_repeats(scenario: Scenario) -> None:
    directions = load_cargo_directions(scenario)
    provider = GapRateProvider()
    horizon = scenario.clock_start + timedelta(days=400)

    def born(seed: int) -> list[Cargo]:
        generator = CargoGenerator(scenario, seed, provider, scenario.clock_start)
        return generator.pop_due(horizon)

    def mark(cargos: list[Cargo]) -> list[tuple[object, ...]]:
        return [
            (cargo.cargo_id, cargo.origin, cargo.dest, cargo.created_at, cargo.load_from, cargo.visibility)
            for cargo in cargos
        ]

    first = born(11)
    assert mark(first) == mark(born(11))
    assert [(cargo.origin, cargo.dest) for cargo in born(12)] != [(cargo.origin, cargo.dest) for cargo in first]

    counts: Counter[tuple[str, str]] = Counter((cargo.origin, cargo.dest) for cargo in first)
    total = sum(directions.weights)
    n = len(first)
    assert n >= 3000
    assert set(counts) <= set(directions.pairs)
    for pair, weight in zip(directions.pairs, directions.weights, strict=True):
        share = counts[pair] / n
        expected = weight / total
        deviation = abs(share - expected)
        limit = max(5 * math.sqrt(expected * (1 - expected) / n), 0.003)
        assert deviation <= limit, f"{pair}: share {share:.4f}, weight {expected:.4f}, n={n}"
