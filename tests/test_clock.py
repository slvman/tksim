from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from tksim.scenario import Scenario
from tksim.world.clock import MSK, SPEED_PRESETS, SimClock
from tksim.world.movement import add_movement, is_night, movement_seconds

START = datetime(2026, 11, 2, 6, 0, tzinfo=MSK)


def test_presets_are_the_ui_set() -> None:
    assert SPEED_PRESETS == {1, 60, 300, 600, 3600}


def test_default_start_is_monday_morning_msk(scenario: Scenario) -> None:
    assert scenario.clock_start == START
    assert scenario.clock_start.strftime("%A") == "Monday"
    assert scenario.tick_seconds == 0.2


def test_segment_keeps_the_accel_that_was_in_force() -> None:
    clock = SimClock(START, 60)
    clock.advance_real(10)
    clock.set_accel(600)
    clock.advance_real(10)
    assert clock.now == START + timedelta(seconds=10 * 60 + 10 * 600)
    assert clock.start == START


def test_pause_stops_accumulation_and_resume_continues() -> None:
    clock = SimClock(START, 600)
    clock.advance_real(1)
    clock.pause()
    frozen = clock.now
    clock.advance_real(100)
    clock.set_accel(60)
    clock.advance_real(50)
    assert clock.now == frozen
    clock.resume()
    clock.advance_real(1)
    assert clock.now == frozen + timedelta(seconds=60)


def test_unknown_accel_is_rejected() -> None:
    clock = SimClock(START, 1)
    with pytest.raises(ValueError):
        clock.set_accel(100)


def test_clock_does_not_move_backwards() -> None:
    clock = SimClock(START, 1)
    clock.advance_real(5)
    with pytest.raises(ValueError):
        clock.jump_to(START)


def test_five_ticks_at_x1_are_one_sim_second(scenario: Scenario, tmp_path) -> None:
    from tksim.world.engine import WorldEngine

    world = WorldEngine(scenario, seed=1, db_path=tmp_path / "ticks.sqlite", run_id="ticks")
    world.set_accel(1)
    for _ in range(5):
        world.tick()
    assert world.clock.now == START + timedelta(seconds=1)
    world.close()


def test_night_is_22_to_06_and_movement_skips_it(scenario: Scenario) -> None:
    assert scenario.night_start.isoformat(timespec="minutes") == "22:00"
    assert scenario.night_end.isoformat(timespec="minutes") == "06:00"
    assert scenario.day_seconds == 16 * 3600
    assert is_night(datetime(2026, 11, 2, 21, 59, tzinfo=MSK), scenario.night_start, scenario.night_end) is False
    assert is_night(datetime(2026, 11, 2, 22, 0, tzinfo=MSK), scenario.night_start, scenario.night_end) is True
    assert is_night(datetime(2026, 11, 3, 5, 59, tzinfo=MSK), scenario.night_start, scenario.night_end) is True
    assert is_night(datetime(2026, 11, 3, 6, 0, tzinfo=MSK), scenario.night_start, scenario.night_end) is False

    day = movement_seconds(600, scenario.km_per_day, scenario.day_seconds)
    assert day == 16 * 3600
    kwargs = {"night_start": scenario.night_start, "night_end": scenario.night_end}
    assert add_movement(START, day, **kwargs) == datetime(2026, 11, 2, 22, 0, tzinfo=MSK)
    assert add_movement(datetime(2026, 11, 2, 22, 0, tzinfo=MSK), day, **kwargs) == datetime(
        2026, 11, 3, 22, 0, tzinfo=MSK
    )
    assert add_movement(datetime(2026, 11, 2, 21, 0, tzinfo=MSK), day, **kwargs) == datetime(
        2026, 11, 3, 21, 0, tzinfo=MSK
    )
    assert add_movement(datetime(2026, 11, 2, 23, 0, tzinfo=MSK), 0, **kwargs) == datetime(
        2026, 11, 2, 23, 0, tzinfo=MSK
    )


def test_movement_across_the_last_fraction_of_the_day_finishes(scenario: Scenario) -> None:
    start = datetime(2026, 11, 2, 21, 59, 59, 200_000, tzinfo=MSK)
    arrived = add_movement(start, 2, night_start=scenario.night_start, night_end=scenario.night_end)
    assert arrived == datetime(2026, 11, 3, 6, 0, 1, 200_000, tzinfo=MSK)


def test_speed_change_does_not_rewrite_elapsed_time(scenario: Scenario, tmp_path) -> None:
    from tksim.world.engine import WorldEngine

    world = WorldEngine(scenario, seed=2, db_path=tmp_path / "speed.sqlite", run_id="speed")
    world.set_accel(60)
    world.advance_real(10)
    world.set_accel(600)
    world.advance_real(10)
    assert world.clock.now == START + timedelta(seconds=6600)
    world.pause()
    frozen = world.clock.now
    world.advance_real(10_000)
    assert world.clock.now == frozen
    row = world.store.run(world.run_id)
    assert row["state"] == "paused"
    assert row["accel"] == 600
    world.close()


def test_x3600_is_local_only(scenario: Scenario, tmp_path) -> None:
    from tksim.world.engine import WorldEngine

    local = WorldEngine(scenario, seed=3, db_path=tmp_path / "local.sqlite", run_id="local", bus_mode="local")
    panda = WorldEngine(scenario, seed=3, db_path=tmp_path / "panda.sqlite", run_id="panda", bus_mode="panda")
    assert local.clock.accel == 600
    assert panda.clock.accel == 300
    local.set_accel(3600)
    assert local.clock.accel == 3600
    with pytest.raises(ValueError):
        panda.set_accel(3600)
    local.close()
    panda.close()
