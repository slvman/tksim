"""Направления грузов по месячной статистике.

Вес пары — число грузов за месяц. Выбор при создании груза пропорционален весу.
Город сценария, которого нет в таблице, на это направление не попадает (вес 0).
Строка таблицы с городом не из сценария пропускается.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tksim.scenario import Scenario


@dataclass(frozen=True, slots=True)
class CargoDirections:
    """Пары с положительным весом, в порядке файла. Нет пары — вес 0."""

    pairs: tuple[tuple[str, str], ...]
    weights: tuple[int, ...]
    skipped: tuple[str, ...]

    def weight(self, origin: str, dest: str) -> int:
        for pair, weight in zip(self.pairs, self.weights, strict=True):
            if pair == (origin, dest):
                return weight
        return 0

    def pick(self, rng: random.Random) -> tuple[str, str]:
        if not self.pairs:
            raise ValueError("no cargo directions with a positive weight")
        return rng.choices(self.pairs, weights=self.weights, k=1)[0]


def cargo_directions_path() -> Path:
    from tksim.resources import resource_path

    return resource_path("data/cargo_directions.json")


def load_cargo_directions(scenario: Scenario, path: Path | None = None) -> CargoDirections:
    source = path or cargo_directions_path()
    document: Any = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"cargo directions must be an object: {source}")
    by_name = _codes_by_name(scenario)
    pairs: list[tuple[str, str]] = []
    weights: list[int] = []
    skipped: list[str] = []
    seen: set[tuple[str, str]] = set()
    for origin_name, dests in document.items():
        if not isinstance(origin_name, str) or not isinstance(dests, dict):
            raise ValueError(f"cargo directions from {origin_name!r} must be an object")
        origin_code = by_name.get(origin_name)
        for dest_name, raw_weight in dests.items():
            if not isinstance(dest_name, str):
                raise ValueError(f"cargo direction city must be a string: {origin_name} → {dest_name!r}")
            label = f"{origin_name} → {dest_name}"
            dest_code = by_name.get(dest_name)
            if origin_code is None or dest_code is None:
                skipped.append(label)
                continue
            if origin_code == dest_code:
                raise ValueError(f"cargo direction must be two cities: {label}")
            weight = _positive_int(raw_weight, label)
            pair = (origin_code, dest_code)
            if pair in seen:
                raise ValueError(f"duplicate cargo direction: {label}")
            seen.add(pair)
            pairs.append(pair)
            weights.append(weight)
    return CargoDirections(tuple(pairs), tuple(weights), tuple(skipped))


def _codes_by_name(scenario: Scenario) -> dict[str, str]:
    by_name: dict[str, str] = {}
    for city in scenario.cities:
        if city.name in by_name:
            raise ValueError(f"duplicate city name: {city.name}")
        by_name[city.name] = city.sim_code
    return by_name


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"cargo direction weight must be a positive integer: {label}")
    return value
