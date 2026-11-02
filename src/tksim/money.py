"""Рубли без копеек. Половина рубля округляется вверх."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def rubles(value: float) -> int:
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
