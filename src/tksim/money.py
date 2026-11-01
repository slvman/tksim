"""Рубли без копеек. Половина рубля округляется вверх."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP


def rubles(value: float) -> int:
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
