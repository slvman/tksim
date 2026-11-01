"""Скользящее окно A2A-диалогов по настенным часам (не по времени симуляции)."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class DialogPulse:
    """Входящий = адресат инициирующего сообщения (ТК); исходящий = кто начал (экспедитор)."""

    window_s: float = 60.0
    now: Callable[[], float] = time.time
    _events: list[tuple[float, str, str]] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)

    def note_start(self, conversation_id: str, *, forwarder_id: str, carrier_id: str) -> bool:
        if conversation_id in self._seen:
            return False
        self._seen.add(conversation_id)
        self._events.append((self.now(), forwarder_id, carrier_id))
        self.prune()
        return True

    def prune(self) -> None:
        cutoff = self.now() - self.window_s
        self._events = [row for row in self._events if row[0] >= cutoff]

    def counts(self, company_id: str) -> tuple[int, int]:
        """(входящие ↓, исходящие ↑) за окно."""
        self.prune()
        incoming = 0
        outgoing = 0
        for _ts, forwarder_id, carrier_id in self._events:
            if carrier_id == company_id:
                incoming += 1
            if forwarder_id == company_id:
                outgoing += 1
        return incoming, outgoing

    def reset(self) -> None:
        self._events.clear()
        self._seen.clear()
