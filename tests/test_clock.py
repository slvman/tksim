from __future__ import annotations

from datetime import datetime, time, timedelta

import pytest

from tksim.scenario import Scenario
from tksim.world.clock import MSK, SPEED_PRESETS, SimClock
from tksim.world.movement import add_movement, in_work, movement_seconds

START = datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
DAY = {"day_start": time(8, 0), "day_end": time(18, 0)}


def test_presets_are_the_ui_set() -> None:
    assert SPEED_PRESETS == {1, 60, 300, 600, 3600}


def test_default_start_is_monday_morning_msk(scenario: Scenario) -> None:
    assert scenario.clock_start == START
    assert scenario.clock_start.strftime("%A") == "Monday"
    assert scenario.tick_seconds == 0.2


def test_segment_keeps_the_accel_that_was_in_force() -> None:
    clock = SimClock(START, 60, **DAY)
    clock.advance_real(10)
    clock.set_accel(600)
    clock.advance_real(10)
    assert clock.now == START + timedelta(seconds=10 * 60 + 10 * 600)
    assert clock.start == START


def test_pause_stops_accumulation_and_resume_continues() -> None:
    clock = SimClock(START, 600, **DAY)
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
    clock = SimClock(START, 1, **DAY)
    with pytest.raises(ValueError):
        clock.set_accel(100)


def test_clock_does_not_move_backwards() -> None:
    clock = SimClock(START, 1, **DAY)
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


def test_workday_is_08_to_18_and_the_clock_jumps(scenario: Scenario) -> None:
    assert scenario.day_start.isoformat(timespec="minutes") == "08:00"
    assert scenario.day_end.isoformat(timespec="minutes") == "18:00"
    assert scenario.dialog_cutoff_min == 20
    assert scenario.day_seconds == 10 * 3600
    assert in_work(datetime(2026, 11, 2, 17, 59, tzinfo=MSK), scenario.day_start, scenario.day_end) is True
    assert in_work(datetime(2026, 11, 2, 18, 0, tzinfo=MSK), scenario.day_start, scenario.day_end) is False
    assert in_work(datetime(2026, 11, 3, 7, 59, tzinfo=MSK), scenario.day_start, scenario.day_end) is False
    assert in_work(datetime(2026, 11, 3, 8, 0, tzinfo=MSK), scenario.day_start, scenario.day_end) is True

    day = movement_seconds(600, scenario.km_per_day, scenario.day_seconds)
    assert day == 10 * 3600
    kwargs = {"day_start": scenario.day_start, "day_end": scenario.day_end}
    assert add_movement(START, day, **kwargs) == datetime(2026, 11, 2, 18, 0, tzinfo=MSK)
    assert add_movement(datetime(2026, 11, 2, 18, 0, tzinfo=MSK), day, **kwargs) == datetime(
        2026, 11, 3, 18, 0, tzinfo=MSK
    )
    assert add_movement(datetime(2026, 11, 2, 17, 0, tzinfo=MSK), day, **kwargs) == datetime(
        2026, 11, 3, 17, 0, tzinfo=MSK
    )
    assert add_movement(datetime(2026, 11, 2, 18, 0, tzinfo=MSK), 0, **kwargs) == datetime(
        2026, 11, 2, 18, 0, tzinfo=MSK
    )
    clock = SimClock(datetime(2026, 11, 2, 17, 0, tzinfo=MSK), 1, **kwargs)
    clock.advance_real(2 * 3600)
    assert clock.now == datetime(2026, 11, 3, 9, 0, tzinfo=MSK)


def test_movement_across_the_last_fraction_of_the_day_finishes(scenario: Scenario) -> None:
    start = datetime(2026, 11, 2, 17, 59, 59, 200_000, tzinfo=MSK)
    arrived = add_movement(start, 2, day_start=scenario.day_start, day_end=scenario.day_end)
    assert arrived == datetime(2026, 11, 3, 8, 0, 1, 200_000, tzinfo=MSK)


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
    assert local.clock.accel == 60
    assert panda.clock.accel == 300
    local.set_accel(3600)
    assert local.clock.accel == 3600
    with pytest.raises(ValueError):
        panda.set_accel(3600)
    local.close()
    panda.close()
