"""На локальной шине итог прогона зависит от seed и сценария, а не от скорости дашборда и длины тика."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from tksim.rates.snapshot import open_default_provider
from tksim.scenario import load_scenario
from tksim.sim.runner import WorldSim
from tksim.world.engine import WorldEngine

DAYS = 2


def _sim(tmp_path: Path, name: str, seed: int) -> WorldSim:
    engine = WorldEngine(load_scenario(), seed=seed, db_path=tmp_path / f"{name}.sqlite")
    return WorldSim(engine, open_default_provider(), seed=seed)


def _trace(sim: WorldSim) -> tuple[list[tuple], list[tuple]]:
    deals = sorted(
        (deal.created_at, deal.cargo_id, deal.kind, deal.carrier_id, deal.truck_id, deal.carrier_rate_rub)
        for deal in sim.deals.values()
    )
    messages = [
        (message.sim_at, message.conversation_id, message.envelope.get("type") if message.envelope else None)
        for message in sim.bus.messages.values()
    ]
    return deals, messages


@pytest.mark.parametrize("seed", [4, 7])
def test_ticks_at_any_speed_repeat_the_event_run(tmp_path: Path, seed: int) -> None:
    event = _sim(tmp_path, "event", seed)
    horizon = event.engine.clock.start + timedelta(days=DAYS)
    event.run_until(horizon)
    expected = _trace(event)
    assert len(expected[0]) >= 10
    for accel, real_seconds in ((60, 0.2), (600, 0.2), (3600, 0.2), (3600, 1.7)):
        sim = _sim(tmp_path, f"tick-{accel}-{real_seconds}", seed)
        sim.engine.set_accel(accel)
        while sim.engine.clock.now < horizon:
            sim.tick(min(real_seconds, (horizon - sim.engine.clock.now).total_seconds() / accel))
        assert sim.engine.clock.now == horizon
        assert _trace(sim) == expected, f"x{accel}, tick {real_seconds} s"


def test_speed_change_mid_run_does_not_change_the_outcome(tmp_path: Path) -> None:
    event = _sim(tmp_path, "event", 4)
    horizon = event.engine.clock.start + timedelta(days=DAYS)
    event.run_until(horizon)
    sim = _sim(tmp_path, "mixed", 4)
    speeds = [60, 3600, 600, 3600]
    turn = 0
    while sim.engine.clock.now < horizon:
        if turn % 50 == 0:
            sim.engine.set_accel(speeds[(turn // 50) % len(speeds)])
        turn += 1
        accel = sim.engine.clock.accel
        sim.tick(min(0.2, (horizon - sim.engine.clock.now).total_seconds() / accel))
    assert _trace(sim) == _trace(event)
