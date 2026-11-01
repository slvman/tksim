"""Лестница ставки входящего груза от средней ATI.

Старт — средняя минус 5%. Потолок — средняя плюс 40%.
Шаг за час симуляции выбирается один раз: 0% с вероятностью 10%,
случайный шаг от 2% до 5% с вероятностью 60%, шаг 5% с вероятностью 30%.
"""

from __future__ import annotations

from dataclasses import dataclass

from tksim.money import rubles

P_ZERO = 0.10
P_BAND = 0.60
BAND_MIN_PCT = 2.0
BAND_MAX_PCT = 5.0
FIXED_STEP_PCT = 5.0
START_DELTA = -0.05
CEILING_DELTA = 0.40


@dataclass(frozen=True, slots=True)
class Ladder:
    average_rub: float
    step_pct: float
    start_rub: float
    ceiling_rub: float

    def price_after(self, hours: int) -> float:
        if hours < 0:
            raise ValueError("hours must be >= 0")
        grown = self.start_rub + self.average_rub * (self.step_pct / 100) * hours
        if grown >= self.ceiling_rub:
            return int(self.ceiling_rub)
        return rubles(grown)


def step_pct(roll: float, band_pct: float) -> float:
    """roll и band_pct — числа из [0, 1] и [2, 5]. Границы включены."""
    if not 0 <= roll <= 1:
        raise ValueError("roll must be inside [0, 1]")
    if not BAND_MIN_PCT <= band_pct <= BAND_MAX_PCT:
        raise ValueError("band step must be inside [2, 5]")
    if roll < P_ZERO:
        return 0.0
    if roll < P_ZERO + P_BAND:
        return band_pct
    return FIXED_STEP_PCT


def make_ladder(average_rub: float, step: float) -> Ladder:
    if average_rub <= 0:
        raise ValueError("average must be positive")
    average = rubles(average_rub)
    return Ladder(
        average_rub=average,
        step_pct=step,
        start_rub=rubles(average * (1 + START_DELTA)),
        ceiling_rub=rubles(average * (1 + CEILING_DELTA)),
    )
