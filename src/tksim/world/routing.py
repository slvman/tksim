"""Длительность рейса: километры сценария и дневное окно, ночь пропускается."""

from __future__ import annotations

from datetime import datetime, timedelta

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
        night_start=scenario.night_start,
        night_end=scenario.night_end,
    )


def service_hours(scenario: Scenario) -> tuple[timedelta, timedelta]:
    return timedelta(hours=scenario.load_hours), timedelta(hours=scenario.unload_hours)
