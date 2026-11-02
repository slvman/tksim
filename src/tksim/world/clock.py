"""Часы симуляции.

Время копится отрезками: реальные секунды отрезка умножаются на тот
множитель, который действовал на этом отрезке. Пауза останавливает
накопление. Смена множителя уже накопленное время не переписывает.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
SPEED_PRESETS = frozenset({1, 60, 300, 600, 3600})


class SimClock:
    def __init__(self, start: datetime, accel: int) -> None:
        ensure_msk(start)
        if accel not in SPEED_PRESETS:
            raise ValueError(f"accel {accel} is not a preset")
        self._start = start
        self._sim = start
        self._accel = accel
        self._paused = False

    @property
    def start(self) -> datetime:
        return self._start

    @property
    def now(self) -> datetime:
        return self._sim

    @property
    def accel(self) -> int:
        return self._accel

    @property
    def paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    def set_accel(self, accel: int) -> None:
        if accel not in SPEED_PRESETS:
            raise ValueError(f"accel {accel} is not a preset")
        self._accel = accel

    def after_real(self, real_seconds: float) -> datetime:
        """Момент симуляции через реальные секунды при текущем множителе; часы не двигает."""
        if real_seconds < 0:
            raise ValueError("real seconds must be >= 0")
        if real_seconds == 0 or self._paused:
            return self._sim
        return self._sim + timedelta(microseconds=round(real_seconds * self._accel * 1_000_000))

    def advance_real(self, real_seconds: float) -> datetime:
        self._sim = self.after_real(real_seconds)
        return self._sim

    def jump_to(self, sim_at: datetime) -> None:
        ensure_msk(sim_at)
        if sim_at < self._sim:
            raise ValueError("cannot move the simulation clock backwards")
        self._sim = sim_at


def ensure_msk(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() != timedelta(hours=3):
        raise ValueError("simulation time must be MSK (+03:00)")
    return moment
