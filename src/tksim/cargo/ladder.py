"""Лестница ставки входящего груза от средней ATI.

Соло (свой поток ТК или экспедитора): старт — средняя плюс
``solo_start_markup_pct`` (по умолчанию 15), потолок роста — максимальный
уровень средних ATI по направлению плюс ``solo_ceiling_markup_pct``
(по умолчанию 10). Проценты живут в настройках грузов, не в константах
формулы. Общий лот: старт и потолок — сама средняя, без наценки. Шаг в
процентах средней выбирается один раз на груз: 0% с вероятностью 10%,
случайный шаг от 2% до 5% с вероятностью 60%, шаг 5% с вероятностью 30%.
``unclaimed_raise_pct`` (по умолчанию 5) оставляет эти проценты; другое число
масштабирует их так, что бывшие 5% становятся им. Средней ATI нет — лестницы
нет. ₽/км лестница не выдумывает.
"""

from __future__ import annotations

from dataclasses import dataclass

from tksim.money import rubles

P_ZERO = 0.10
P_BAND = 0.60
BAND_MIN_PCT = 2.0
BAND_MAX_PCT = 5.0
FIXED_STEP_PCT = 5.0
DEFAULT_SOLO_START_MARKUP_PCT = 15.0
DEFAULT_SOLO_CEILING_MARKUP_PCT = 10.0
# Доля для страницы маржи, если модель ещё не подставила настройку.
START_DELTA = DEFAULT_SOLO_START_MARKUP_PCT / 100
# Прежний шаг. 5 оставляет розыгрыш step_pct как был.
DEFAULT_UNCLAIMED_RAISE_PCT = FIXED_STEP_PCT


def markup_factor(pct: float) -> float:
    return 1.0 + pct / 100.0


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
        price = int(ceiling) if grown >= ceiling else rubles(grown)
        return max(int(self.start_rub), price)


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


def make_ladder(
    average_rub: float,
    step: float,
    ceiling_rub: float | None = None,
    *,
    shared: bool = False,
    start_markup_pct: float = DEFAULT_SOLO_START_MARKUP_PCT,
    ceiling_markup_pct: float = DEFAULT_SOLO_CEILING_MARKUP_PCT,
) -> Ladder:
    """Лестница от средней. ``shared`` — общий лот: старт и потолок по умолчанию — средняя.

    Соло без ``ceiling_rub``: потолок средняя плюс ``ceiling_markup_pct``.
    Живой прогон подставляет ``RateQuote.growth_ceiling_rub``.
    """
    if average_rub <= 0:
        raise ValueError("average must be positive")
    average = rubles(average_rub)
    start_pct = 0.0 if shared else start_markup_pct
    if ceiling_rub is None:
        ceiling = average if shared else rubles(average * markup_factor(ceiling_markup_pct))
    else:
        ceiling = rubles(ceiling_rub)
    return Ladder(
        average_rub=average,
        step_pct=step,
        start_rub=rubles(average * markup_factor(start_pct)),
        ceiling_rub=ceiling,
    )
