"""Скользящее окно A2A-диалогов по настенным часам и направление ↓/↑."""

from __future__ import annotations

from tksim.web.pulse import DialogPulse


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def test_dialog_direction_outgoing_is_forwarder_incoming_is_carrier() -> None:
    clock = FakeClock()
    pulse = DialogPulse(window_s=60, now=clock)
    pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК3")
    assert pulse.counts("Эксп1") == (0, 1)  # ↓0 ↑1
    assert pulse.counts("ТК3") == (1, 0)  # ↓1 ↑0
    assert pulse.counts("ТК1") == (0, 0)


def test_sliding_window_drops_events_after_sixty_real_seconds() -> None:
    clock = FakeClock()
    pulse = DialogPulse(window_s=60, now=clock)
    pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1")
    clock.advance(30)
    pulse.note_start("local-2", forwarder_id="Эксп1", carrier_id="ТК2")
    assert pulse.counts("Эксп1") == (0, 2)
    assert pulse.counts("ТК1") == (1, 0)
    assert pulse.counts("ТК2") == (1, 0)
    clock.advance(31)  # первый диалог выходит из окна 60 с
    assert pulse.counts("Эксп1") == (0, 1)
    assert pulse.counts("ТК1") == (0, 0)
    assert pulse.counts("ТК2") == (1, 0)
    clock.advance(30)
    assert pulse.counts("Эксп1") == (0, 0)
    assert pulse.counts("ТК2") == (0, 0)


def test_pause_and_sim_speed_do_not_affect_wall_window() -> None:
    """Окно живёт настенными часами: пауза симуляции и ×accel не двигают FakeClock."""
    clock = FakeClock()
    pulse = DialogPulse(window_s=60, now=clock)
    pulse.note_start("local-1", forwarder_id="Эксп2", carrier_id="ТК2")
    # «пауза» и «×3600» — просто ничего не делают с now()
    assert pulse.counts("Эксп2") == (0, 1)
    clock.advance(59.9)
    assert pulse.counts("Эксп2") == (0, 1)
    clock.advance(0.2)
    assert pulse.counts("Эксп2") == (0, 0)


def test_duplicate_conversation_id_counted_once() -> None:
    clock = FakeClock()
    pulse = DialogPulse(window_s=60, now=clock)
    assert pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1") is True
    assert pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1") is False
    assert pulse.counts("Эксп1") == (0, 1)


def test_reset_clears_pulse() -> None:
    clock = FakeClock()
    pulse = DialogPulse(window_s=60, now=clock)
    pulse.note_start("local-1", forwarder_id="Эксп1", carrier_id="ТК1")
    pulse.reset()
    assert pulse.counts("Эксп1") == (0, 0)
    assert pulse.counts("ТК1") == (0, 0)
