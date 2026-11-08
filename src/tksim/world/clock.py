"""Часы симуляции.

Время копится отрезками: реальные секунды отрезка умножаются на тот
множитель, который действовал на этом отрезке. Пауза останавливает
накопление. Смена множителя уже накопленное время не переписывает.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from tksim.world.movement import add_work, snap_forward

MSK = timezone(timedelta(hours=3))
SPEED_PRESETS = frozenset({60, 600, 1200, 2400, 3600})


class SimClock:
    def __init__(self, start: datetime, accel: int, *, day_start: time, day_end: time) -> None:
        ensure_msk(start)
        if accel not in SPEED_PRESETS:
            raise ValueError(f"accel {accel} is not a preset")
        self._day_start = day_start
        self._day_end = day_end
        self._start = snap_forward(start, day_start, day_end)
        self._sim = self._start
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

    def set_day(self, day_start: time, day_end: time) -> None:
        self._day_start = day_start
        self._day_end = day_end
        self._sim = snap_forward(self._sim, day_start, day_end)

    def after_real(self, real_seconds: float) -> datetime:
        """Момент симуляции через реальные секунды при текущем множителе; часы не двигает.

        Секунды симуляции — рабочие. Конец дня перескакивает на следующее утро,
        интервал до начала дня не занимает ни реального, ни симуляционного времени.
        """
        if real_seconds < 0:
            raise ValueError("real seconds must be >= 0")
        if real_seconds == 0 or self._paused:
            return self._sim
        return add_work(
            self._sim,
            real_seconds * self._accel,
            day_start=self._day_start,
            day_end=self._day_end,
        )

    def advance_real(self, real_seconds: float) -> datetime:
        self._sim = self.after_real(real_seconds)
        return self._sim

    def jump_to(self, sim_at: datetime) -> None:
        ensure_msk(sim_at)
        landed = snap_forward(sim_at, self._day_start, self._day_end)
        if landed < self._sim:
            raise ValueError("cannot move the simulation clock backwards")
        self._sim = landed


def ensure_msk(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() != timedelta(hours=3):
        raise ValueError("simulation time must be MSK (+03:00)")
    return moment
