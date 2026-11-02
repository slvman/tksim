"""Скользящее окно A2A-диалогов: последний час симуляции и направление ↓/↑."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from tksim.web.app import create_app
from tksim.web.pulse import DialogPulse
from tksim.world.clock import MSK


def _moment(hour: int = 8, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 11, 3, hour, minute, second, tzinfo=MSK)


def test_dialog_direction_outgoing_is_forwarder_incoming_is_carrier() -> None:
    pulse = DialogPulse()
    now = _moment()
    pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК3", sim_at=now)
    assert pulse.counts("Эксп1", sim_now=now) == (0, 1)  # ↓0 ↑1
    assert pulse.counts("ТК3", sim_now=now) == (1, 0)  # ↓1 ↑0
    assert pulse.counts("ТК1", sim_now=now) == (0, 0)


def test_sliding_window_drops_starts_older_than_one_sim_hour() -> None:
    pulse = DialogPulse()
    start = _moment()
    pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1", sim_at=start)
    pulse.note_start(
        "local-2",
        forwarder_id="Эксп1",
        carrier_id="ТК2",
        sim_at=start + timedelta(minutes=30),
    )
    at_second = start + timedelta(minutes=30)
    assert pulse.counts("Эксп1", sim_now=at_second) == (0, 2)
    assert pulse.counts("ТК1", sim_now=at_second) == (1, 0)
    assert pulse.counts("ТК2", sim_now=at_second) == (1, 0)
    later = start + timedelta(minutes=61)  # первому старту 61 мин, второму 31
    assert pulse.counts("Эксп1", sim_now=later) == (0, 1)
    assert pulse.counts("ТК1", sim_now=later) == (0, 0)
    assert pulse.counts("ТК2", sim_now=later) == (1, 0)
    assert pulse.counts("Эксп1", sim_now=start + timedelta(minutes=91)) == (0, 0)
    assert pulse.counts("ТК2", sim_now=start + timedelta(minutes=91)) == (0, 0)


def test_younger_than_sim_hour_counts_and_wall_clock_does_not(monkeypatch) -> None:
    """Моложе часа симуляции считается, старше — нет. Настенные часы окно не двигают."""
    wall = _Wall()
    monkeypatch.setattr(time, "time", wall)
    pulse = DialogPulse()
    start = _moment()
    pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1", sim_at=start)

    young = start + timedelta(seconds=3599)
    assert pulse.counts("Эксп1", sim_now=young) == (0, 1)
    assert pulse.counts("ТК1", sim_now=young) == (1, 0)
    # Ровно час ещё внутри окна: старт был в последний час симуляции.
    assert pulse.counts("Эксп1", sim_now=start + timedelta(hours=1)) == (0, 1)

    wall.advance(10_000)  # настенные часы ушли, время симуляции — нет
    assert pulse.counts("Эксп1", sim_now=young) == (0, 1)
    assert pulse.counts("ТК1", sim_now=young) == (1, 0)

    aged = start + timedelta(seconds=3601)
    assert pulse.counts("Эксп1", sim_now=aged) == (0, 0)
    assert pulse.counts("ТК1", sim_now=aged) == (0, 0)


def test_duplicate_conversation_id_counted_once() -> None:
    pulse = DialogPulse()
    now = _moment()
    assert pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1", sim_at=now) is True
    assert pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1", sim_at=now) is False
    assert pulse.counts("Эксп1", sim_now=now) == (0, 1)


def test_reset_clears_pulse_and_same_id_can_count_again() -> None:
    pulse = DialogPulse()
    now = _moment()
    pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1", sim_at=now)
    pulse.reset()
    assert pulse.counts("Эксп1", sim_now=now) == (0, 0)
    assert pulse.counts("ТК1", sim_now=now) == (0, 0)
    assert pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1", sim_at=now) is True
    assert pulse.counts("Эксп1", sim_now=now) == (0, 1)


def test_pause_and_wall_clock_do_not_age_api_pulse_reset_clears_it(tmp_path, monkeypatch) -> None:
    """Живой прогон: пауза и настенные часы не старят ↓/↑, сброс обнуляет окно."""
    wall = _Wall()
    monkeypatch.setattr(time, "time", wall)
    app = create_app(db_path=tmp_path / "pulse.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        for _ in range(80):
            session.tick(0.05)
            if session.sim.bus.conversations:
                break
        else:
            raise AssertionError("за 80 тиков не открылся ни один диалог")
        fresh = _pulse_rows(client)
        assert any(incoming or outgoing for _company, incoming, outgoing in fresh)

        wall.advance(10_000)
        session.pause()
        frozen = session.engine.clock.now
        session.tick(120)
        assert session.engine.clock.now == frozen
        assert _pulse_rows(client) == fresh

        session.engine.clock.jump_to(frozen + timedelta(hours=1, seconds=1))
        assert all(incoming == 0 and outgoing == 0 for _company, incoming, outgoing in _pulse_rows(client))

        # Сброс обнуляет окно, даже если старт всё ещё попал бы в час нового прогона.
        session.pulse.note_start(
            "local-probe",
            forwarder_id="Эксп1",
            carrier_id="ТК1",
            sim_at=session.engine.clock.now,
        )
        assert any(company == "Эксп1" and outgoing for company, _incoming, outgoing in _pulse_rows(client))
        reset = client.post("/api/sim/reset").json()
        assert all(row["dialogs_in"] == 0 and row["dialogs_out"] == 0 for row in reset["companies"])


class _Wall:
    def __init__(self) -> None:
        self.value = 1_700_000_000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _pulse_rows(client: TestClient) -> list[tuple[str, int, int]]:
    rows = client.get("/api/companies").json()
    return [(row["id"], row["dialogs_in"], row["dialogs_out"]) for row in rows]
