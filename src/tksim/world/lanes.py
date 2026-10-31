"""Километры сценария: дуга большого круга × 1,25, округление до километра.

Три пары в ``scenario.toml`` заданы вручную и этой формулой не проверяются:
Москва–Санкт-Петербург 710, Москва–Казань 820, Москва–Краснодар 1350.
"""

from __future__ import annotations

import math

EARTH_RADIUS_KM = 6371.0
ROAD_FACTOR = 1.25


def great_circle_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    haven = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    haven = min(1.0, haven)
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(haven))


def formula_km(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    return round(great_circle_km(lat1, lon1, lat2, lon2) * ROAD_FACTOR)
