"""Рабочий день 08:00–18:00: скачок часов, тишина перед концом, обрыв диалогов."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from tksim.rates.provider import GapRateProvider
from tksim.scenario import Scenario
from tksim.sim.runner import WorldSim
from tksim.world.clock import MSK
from tksim.world.engine import WorldEngine
from tksim.world.movement import subtract_work, work_between

QUIET = datetime(2026, 11, 2, 17, 40, tzinfo=MSK)
CLOSE = datetime(2026, 11, 2, 18, 0, tzinfo=MSK)
MORNING = datetime(2026, 11, 3, 8, 0, tzinfo=MSK)


def test_ladder_hour_across_the_jump_is_one_working_hour(scenario: Scenario) -> None:
    start = datetime(2026, 11, 2, 17, 30, tzinfo=MSK)
    end = datetime(2026, 11, 3, 8, 30, tzinfo=MSK)
    assert work_between(start, end, day_start=scenario.day_start, day_end=scenario.day_end) == 3600
    assert subtract_work(end, 3600, day_start=scenario.day_start, day_end=scenario.day_end) == start


def test_quiet_period_blocks_a_new_dialog_and_eighteen_closes_the_open_one(
    scenario: Scenario, tmp_path: Path
) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "day.sqlite", run_id="day")
    sim = WorldSim(engine, GapRateProvider(), seed=4)
    opened = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-DAY", title="день")
    assert opened is not None and opened.open
    engine.clock.jump_to(QUIET)
    assert sim._dialogs_allowed() is False
    assert sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК2", cargo_id="C-LATE", title="поздно") is None
    assert opened.open
    sim.run_until(CLOSE)
    assert engine.clock.now == MORNING
    assert all(not item.open for item in sim.bus.conversations.values())
    assert sim.day_ends == [CLOSE]
    assert sim._dialogs_allowed() is True
    again = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК2", cargo_id="C-NEXT", title="утро")
    assert again is not None and again.open
    engine.close()


def test_seed_four_does_not_open_dialogs_in_the_last_twenty_minutes(scenario: Scenario, tmp_path: Path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "seed4.sqlite", run_id="seed4")
    sim = WorldSim(engine, GapRateProvider(), seed=4)
    sim.run_until(MORNING)
    starts: dict[str, datetime] = {}
    for message in sim.bus.messages.values():
        if message.sim_at is None:
            continue
        previous = starts.get(message.conversation_id)
        if previous is None or message.sim_at < previous:
            starts[message.conversation_id] = message.sim_at
    for moment in starts.values():
        if moment.date() == QUIET.date():
            assert moment < QUIET
    assert engine.clock.now == MORNING
    assert not any(item.open for item in sim.bus.conversations.values())
    engine.close()
