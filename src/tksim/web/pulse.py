"""Скользящее окно стартов A2A-диалогов: последний час времени симуляции.

Час — 3600 сим-секунд. Скорость дашборда окно не масштабирует, настенные часы
его не двигают: возраст события считается только по переданному времени симуляции.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from tksim.world.movement import subtract_work

# Час симуляции. Не зависит от множителя скорости.
SIM_HOUR = timedelta(hours=1)


@dataclass
class DialogPulse:
    """↓ входящий — адресат старта (ТК); ↑ исходящий — кто начал (экспедитор)."""

    window: timedelta = SIM_HOUR
    day_start: time | None = None
    day_end: time | None = None
    _events: list[tuple[datetime, str, str]] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)

    def note_start(
        self,
        conversation_id: str,
        *,
        forwarder_id: str,
        carrier_id: str,
        sim_at: datetime,
    ) -> bool:
        if conversation_id in self._seen:
            return False
        self._seen.add(conversation_id)
        self._events.append((sim_at, forwarder_id, carrier_id))
        self.prune(sim_at)
        return True

    def prune(self, sim_now: datetime) -> None:
        if self.day_start is not None and self.day_end is not None:
            cutoff = subtract_work(sim_now, self.window.total_seconds(), day_start=self.day_start, day_end=self.day_end)
        else:
            cutoff = sim_now - self.window
        self._events = [row for row in self._events if row[0] >= cutoff]

    def counts(self, company_id: str, *, sim_now: datetime) -> tuple[int, int]:
        """(входящие ↓, исходящие ↑) за последний час симуляции."""
        self.prune(sim_now)
        incoming = 0
        outgoing = 0
        for _sim_at, forwarder_id, carrier_id in self._events:
            if carrier_id == company_id:
                incoming += 1
            if forwarder_id == company_id:
                outgoing += 1
        return incoming, outgoing

    def reset(self) -> None:
        self._events.clear()
        self._seen.clear()
