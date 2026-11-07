"""Длительность рейса: километры сценария за рабочие часы дня."""

from __future__ import annotations

from datetime import datetime

from tksim.scenario import Scenario
from tksim.world.movement import add_movement, movement_seconds


def travel_seconds(scenario: Scenario, origin: str, dest: str) -> int:
    if origin == dest:
        return 0
    km = scenario.lane(origin, dest).km
    return movement_seconds(km, scenario.km_per_day, scenario.day_seconds)


def arrive_at(scenario: Scenario, depart: datetime, origin: str, dest: str) -> datetime:
    return add_movement(
        depart,
        travel_seconds(scenario, origin, dest),
        day_start=scenario.day_start,
        day_end=scenario.day_end,
    )
