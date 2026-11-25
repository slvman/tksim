"""Снимок ставки. Лестница груза читает только average_prices без НДС.

Цену 20 т на другой вес пропорционально не пересчитываем: нет совместимого
источника — явный gap. price_prediction и общий индекс среднюю не подменяют.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tksim.money import rubles

TONNAGE_ENUM = (1.5, 3.0, 5.0, 10.0, 20.0)
LADDER_TONNAGE_T = 20.0


@dataclass(frozen=True, slots=True)
class RateQuote:
    from_city_id: int
    to_city_id: int
    body_type: str
    tonnage_t: float
    weight_t: float
    vat_basis: str
    source: str
    average_rub: float | None
    average_rub_per_km: float | None
    upper_rub_per_km: float | None
    bottom_rub_per_km: float | None
    distance_km: float | None
    demo: bool

    @property
    def spread_rub_per_km(self) -> float | None:
        if self.upper_rub_per_km is None or self.bottom_rub_per_km is None:
            return None
        return self.upper_rub_per_km - self.bottom_rub_per_km

    def usable_average(self) -> float | None:
        if self.source != "average_prices" or self.vat_basis != "without_vat":
            return None
        if self.tonnage_t != LADDER_TONNAGE_T or self.weight_t != LADDER_TONNAGE_T:
            return None
        return self.average_rub

    def bounds_rub(self) -> tuple[int | None, int | None]:
        """Мин и макс направления в рублях: нижняя и верхняя цена за км × расстояние снимка.

        То же округление, что у средней в рублях. Нет годной средней, расстояния,
        нижней или верхней цены — эта граница None. Среднюю на место границы не подставляем.
        """
        if self.usable_average() is None or self.distance_km is None or self.distance_km <= 0:
            return None, None
        low = None if self.bottom_rub_per_km is None else rubles(self.bottom_rub_per_km * self.distance_km)
        high = None if self.upper_rub_per_km is None else rubles(self.upper_rub_per_km * self.distance_km)
        return low, high

    def average_ceiling_rub(self) -> int | None:
        """Потолок роста цены груза: максимальный уровень средних ставок ATI, целые рубли.

        Уровни — Average и верх из средних. Каждый ₽/км умножается на километры
        снимка (``distance_km``), с тем же округлением, что у средней в рублях.
        Нет ₽/км или километров — этот уровень не выдумывается. Годная средняя
        в рублях (``PricesInRub``) тоже уровень Average: её не пересчитываем в ₽/км.
        Нижняя цена разброса для графика «Направления» в потолок не входит.
        Нет ни одного уровня — None: цена груза не растёт.
        """
        levels: list[int] = []
        published = self.usable_average()
        if published is not None:
            levels.append(rubles(published))
        distance = self.distance_km
        if distance is not None and distance > 0:
            if self.average_rub_per_km is not None:
                levels.append(rubles(self.average_rub_per_km * distance))
            if self.upper_rub_per_km is not None:
                levels.append(rubles(self.upper_rub_per_km * distance))
        if not levels:
            return None
        return max(levels)

    def growth_ceiling_rub(self, *, shared: bool, ceiling_markup_pct: float = 10.0) -> int | None:
        """Потолок лестницы этого груза в рублях. ₽/км не выдумываются.

        Общий лот — годная средняя ATI. Соло — максимальный уровень средних
        (``average_ceiling_rub``) плюс ``ceiling_markup_pct`` из настроек
        (по умолчанию 10). Нет уровня — None: цена не растёт.
        """
        if shared:
            average = self.usable_average()
            return None if average is None else rubles(average)
        peak = self.average_ceiling_rub()
        return None if peak is None else rubles(peak * (1 + ceiling_markup_pct / 100))


def gap_quote(
    *,
    from_city_id: int,
    to_city_id: int,
    body_type: str,
    weight_t: float,
    tonnage_t: float | None = None,
) -> RateQuote:
    return RateQuote(
        from_city_id=from_city_id,
        to_city_id=to_city_id,
        body_type=body_type,
        tonnage_t=LADDER_TONNAGE_T if tonnage_t is None else tonnage_t,
        weight_t=weight_t,
        vat_basis="without_vat",
        source="gap",
        average_rub=None,
        average_rub_per_km=None,
        upper_rub_per_km=None,
        bottom_rub_per_km=None,
        distance_km=None,
        demo=False,
    )


def parse_average_prices(
    raw: dict[str, Any],
    *,
    from_city_id: int,
    to_city_id: int,
    body_type: str,
    weight_t: float,
    demo: bool,
) -> RateQuote:
    """Берёт только явно присутствующие поля ответа средних ставок."""
    if weight_t != LADDER_TONNAGE_T:
        return gap_quote(
            from_city_id=from_city_id,
            to_city_id=to_city_id,
            body_type=body_type,
            weight_t=weight_t,
        )
    if raw.get("WithNDS") is True:
        return gap_quote(
            from_city_id=from_city_id,
            to_city_id=to_city_id,
            body_type=body_type,
            weight_t=weight_t,
        )
    prices_raw = raw.get("Prices")
    prices = prices_raw if isinstance(prices_raw, dict) else {}
    in_rub_raw = raw.get("PricesInRub")
    in_rub = in_rub_raw if isinstance(in_rub_raw, dict) else {}
    average_per_km = _number(prices.get("AveragePrice"))
    upper = _number(prices.get("UpperPrice"))
    bottom = _number(prices.get("BottomPrice"))
    average_rub = _number(in_rub.get("AveragePrice"))
    distance = _number(raw.get("Distance"))
    if average_rub is None:
        return gap_quote(
            from_city_id=from_city_id,
            to_city_id=to_city_id,
            body_type=body_type,
            weight_t=weight_t,
        )
    average_rub = rubles(average_rub)
    return RateQuote(
        from_city_id=from_city_id,
        to_city_id=to_city_id,
        body_type=body_type,
        tonnage_t=LADDER_TONNAGE_T,
        weight_t=weight_t,
        vat_basis="without_vat",
        source="average_prices",
        average_rub=average_rub,
        average_rub_per_km=average_per_km,
        upper_rub_per_km=upper,
        bottom_rub_per_km=bottom,
        distance_km=distance,
        demo=demo,
    )


def mean_spread(quotes: list[RateQuote]) -> float | None:
    spreads = [quote.spread_rub_per_km for quote in quotes if quote.spread_rub_per_km is not None]
    if not spreads:
        return None
    return sum(spreads) / len(spreads)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)
