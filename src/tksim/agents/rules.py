"""Правила экспедитора и ТК без торга. Чистые функции, их проверяют тесты."""

from __future__ import annotations

from tksim.money import rubles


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


def _reaches(value: float, threshold: float) -> bool:
    # Граница +10% на двоичной дроби иначе оказывается чуть выше ровного числа.
    return value + 1e-6 >= threshold


def passes_one_way(
    rate: float,
    cost: float,
    *,
    origin_is_home: bool,
    dest_is_home: bool,
    home_ratio: float,
    return_ratio: float,
) -> bool:
    ratio = return_ratio if dest_is_home and not origin_is_home else home_ratio
    return _reaches(rate, cost * (1 + ratio / 100))


def passes_round(leg_rates: list[float], leg_costs: list[float], round_ratio: float) -> bool:
    if not leg_rates or len(leg_rates) != len(leg_costs):
        raise ValueError("round needs paired legs")
    return _reaches(sum(leg_rates), sum(leg_costs) * (1 + round_ratio / 100))


def instant_take(rate: float, cost: float, ratio: float) -> bool:
    return _reaches(rate, cost * (1 + ratio / 100))
