"""Лестница ставки входящего груза от средней ATI.

Старт — средняя минус 5%. Потолок прямого груза ТК — средняя плюс
``unclaimed_raise_max_carrier_pct`` (по умолчанию 20%), у экспедитора и общего
лота — плюс ``unclaimed_raise_max_group_pct`` (по умолчанию 40%). Шаг в процентах средней выбирается один раз на груз:
0% с вероятностью 10%, случайный шаг от 2% до 5% с вероятностью 60%,
шаг 5% с вероятностью 30%. ``unclaimed_raise_pct`` (по умолчанию 5) оставляет
эти проценты; другое число масштабирует их так, что бывшие 5% становятся им.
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
# Прежний шаг. 5 оставляет розыгрыш step_pct как был.
DEFAULT_UNCLAIMED_RAISE_PCT = FIXED_STEP_PCT
# Прямой груз одной ТК. Экспедитор и общий лот держат прежний потолок +40%.
DEFAULT_UNCLAIMED_RAISE_MAX_CARRIER_PCT = 20.0
DEFAULT_UNCLAIMED_RAISE_MAX_GROUP_PCT = 40.0


@dataclass(frozen=True, slots=True)
class Ladder:
    average_rub: float
    step_pct: float
    start_rub: float
    ceiling_rub: float

    def price_after(
        self,
        hours: int,
        *,
        step_pct: float | None = None,
        ceiling_rub: float | None = None,
    ) -> float:
        if hours < 0:
            raise ValueError("hours must be >= 0")
        step = self.step_pct if step_pct is None else step_pct
        ceiling = self.ceiling_rub if ceiling_rub is None else ceiling_rub
        if step < 0:
            raise ValueError("step must be >= 0")
        grown = self.start_rub + self.average_rub * (step / 100) * hours
        if grown >= ceiling:
            return int(ceiling)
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


def raise_step_pct(rolled_pct: float, configured_pct: float) -> float:
    """Процент шага от средней. 5 — прежний ``step_pct`` груза.

    Иное число масштабирует розыгрыш: бывшие 5% становятся этим процентом,
    полоса 2–5% сжимается или растягивается вместе с ним, ноль остаётся нулём.
    """
    if configured_pct == DEFAULT_UNCLAIMED_RAISE_PCT:
        return rolled_pct
    return rolled_pct * (configured_pct / DEFAULT_UNCLAIMED_RAISE_PCT)


def unclaimed_max_raise_pct(
    *,
    shared: bool,
    owner_kind: str | None,
    carrier_pct: float,
    group_pct: float,
) -> float:
    """Прямой груз одной ТК — свой потолок. Груз экспедитора и общий лот — другой."""
    if not shared and owner_kind == "carrier":
        return carrier_pct
    return group_pct


def raise_ceiling_rub(average_rub: float, max_raise_pct: float) -> int:
    """Потолок: средняя плюс ``max_raise_pct`` процентов. 40 — прежние +40%."""
    return rubles(average_rub * (1 + max_raise_pct / 100))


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
