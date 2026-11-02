"""Правила экспедитора и ТК без торга. Чистые функции, их проверяют тесты."""

from __future__ import annotations

import math
from collections.abc import Sequence

from tksim.money import rubles

# Мгновенное «Готов» — та же проверка, что порог машины, плюс эти пункты.
INSTANT_MARGIN_EXTRA = 5.0
# Общая маржа двух рейсов одной машины. Сравнение строгое: ровно 5 % пару не открывает.
ROUND_COMBINED_MARGIN_PCT = 5.0


def offer_rate(price_rub: float, margin_pct: float) -> int:
    return rubles(price_rub * (1 - margin_pct / 100))


def starting_margin_pct(
    *,
    desired: float,
    lift_max: float,
    spread: float | None,
    mean_spread: float | None,
    roll: float,
) -> float:
    """Если разброс направления больше среднего, старт поднимается на 0…lift_max процентных пунктов."""
    if not 0 <= roll <= 1:
        raise ValueError("roll must be inside [0, 1]")
    if spread is not None and mean_spread is not None and spread > mean_spread:
        return desired + roll * lift_max
    return desired


def reduce_margin(margin_pct: float, points: float, floor: float) -> float:
    return max(floor, margin_pct - points)


def collection_minutes(roll: float, low: float, high: float) -> float:
    if not 0 <= roll <= 1:
        raise ValueError("roll must be inside [0, 1]")
    return low + roll * (high - low)


def deadline_seconds(sim_minutes: int, *, bus_mode: str, accel: int, real_floor_seconds: int) -> int:
    """Срок в секундах симуляции. Реальный минимум — только для сети Panda: на локальной шине
    доставка мгновенна, и срок не должен зависеть от скорости."""
    if bus_mode == "local":
        return sim_minutes * 60
    return max(sim_minutes * 60, real_floor_seconds * accel)


def cost_rub(average_rub: float, factor: float) -> int:
    return rubles(average_rub * factor)


def direction_margin(origin: str, dest: str, home: str) -> float:
    """Направление относительно дома ТК: домой 4, выезд из дома 12, плечо мимо дома 10."""
    if dest == home and origin != home:
        return 4.0
    if origin == home:
        return 12.0
    return 10.0


def idle_relief(hours: float) -> float:
    """Один пункт за каждые 3 часа простоя, не больше 8."""
    if hours < 0:
        hours = 0.0
    return min(8.0, hours / 3.0)


def chain_margin(away_trips: int) -> float:
    """Плюс 3 пункта за рейс не домой в хвосте цепочки, не больше 9."""
    if away_trips < 0:
        raise ValueError("away trips must be >= 0")
    return min(9.0, away_trips * 3.0)


def away_tail(destinations: Sequence[str], home: str) -> int:
    """Хвост привязок с конца, пока пункт выгрузки не дом. Рейс домой обрывает цепочку."""
    count = 0
    for dest in reversed(tuple(destinations)):
        if dest == home:
            break
        count += 1
    return count


def carrier_margin(*, direction: float, idle_hours: float, away_trips: int) -> float:
    """Маржа в процентных пунктах поверх себестоимости, зажатая в [0, 30]."""
    raw = direction - idle_relief(idle_hours) + chain_margin(away_trips)
    return min(30.0, max(0.0, raw))


def passes_margin(rate: float, cost: float, margin: float) -> bool:
    # Граница на двоичной дроби иначе оказывается чуть выше ровного числа.
    return rate + 1e-6 >= cost * (1 + margin / 100)


def combined_margin_clears(rate_a: float, rate_b: float, cost_a: float, cost_b: float) -> bool:
    """Пара проходит, когда общая маржа строго больше 5 % от суммы себестоимостей.

    Общая маржа = (ставка₁ + ставка₂ − себестоимость₁ − себестоимость₂) / (себестоимость₁ + себестоимость₂).
    Ровно 5 % не проходит. Обычный порог каждого плеча здесь не проверяется.
    """
    total_cost = cost_a + cost_b
    if total_cost <= 0:
        return False
    return (rate_a + rate_b) * 100 > total_cost * (100 + ROUND_COMBINED_MARGIN_PCT)


def minimum_combined_rate(partner_rate: float, cost: float, partner_cost: float) -> int:
    """Наименьшая целая ставка, с которой пара уже строго выше 5 %."""
    if cost < 0 or partner_cost < 0:
        raise ValueError("cost must be >= 0")
    need = (cost + partner_cost) * (100 + ROUND_COMBINED_MARGIN_PCT) - partner_rate * 100
    if need <= 0:
        return 0
    candidate = int(need // 100) + 1
    if not combined_margin_clears(candidate, partner_rate, cost, partner_cost):
        candidate += 1
    while candidate > 0 and combined_margin_clears(candidate - 1, partner_rate, cost, partner_cost):
        candidate -= 1
    return candidate


def minimum_rate(cost: float, margin: float) -> int:
    """Наименьшая целая ставка, которая проходит порог этой маржи."""
    if cost < 0:
        raise ValueError("cost must be >= 0")
    threshold = cost * (1 + margin / 100)
    candidate = max(0, math.ceil(threshold - 1e-6))
    if not passes_margin(candidate, cost, margin):
        candidate += 1
    while candidate > 0 and passes_margin(candidate - 1, cost, margin):
        candidate -= 1
    return candidate
