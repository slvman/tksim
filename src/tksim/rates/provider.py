"""Провайдер ставки. Без токена сеть не вызывается, ответ — явный gap.

Живой вызов ATI — транспорт, который подставляют снаружи. Тесты подают
фикстуру. Демо-цифры не попадают в колонку боевой цены: у снимка свой флаг.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tksim.rates.quote import LADDER_TONNAGE_T, RateQuote, gap_quote, parse_average_prices


class RateProvider:
    def quote(self, *, from_city_id: int, to_city_id: int, body_type: str, weight_t: float) -> RateQuote:
        raise NotImplementedError

    def lane_quotes(self) -> list[RateQuote]:
        return []


class GapRateProvider(RateProvider):
    """Нет токена и нет фикстуры: каждый запрос — gap, без выдуманной цены."""

    def quote(self, *, from_city_id: int, to_city_id: int, body_type: str, weight_t: float) -> RateQuote:
        return gap_quote(
            from_city_id=from_city_id,
            to_city_id=to_city_id,
            body_type=body_type,
            weight_t=weight_t,
        )


def average_prices_payload(*, from_city_id: int, to_city_id: int, body_type: str) -> dict[str, Any]:
    """Тело POST /priceline/license/v1/average_prices. Тоннаж только 20, без НДС."""
    return {
        "From": {"CityId": from_city_id},
        "To": {"CityId": to_city_id},
        "CarType": body_type,
        "Tonnage": LADDER_TONNAGE_T,
        "WithNds": False,
        "RoundTrip": False,
    }


class FixtureRateProvider(RateProvider):
    def __init__(self, document: dict[str, Any]) -> None:
        if document.get("demo") is not True:
            raise ValueError("rate fixture must be marked demo")
        if document.get("source") != "average_prices":
            raise ValueError("ladder fixture source must be average_prices")
        if document.get("vat_basis") != "without_vat":
            raise ValueError("rate fixture must be without_vat")
        self.demo = True
        self.captured_on = None
        self.source_path: Path | None = None
        self._body = str(document.get("body_type") or "tent")
        self._rows: dict[tuple[int, int], dict[str, Any]] = {}
        for row in document["lanes"]:
            key = (int(row["from_city_id"]), int(row["to_city_id"]))
            self._rows[key] = row

    @classmethod
    def from_path(cls, path: Path | str) -> FixtureRateProvider:
        source = Path(path)
        provider = cls(json.loads(source.read_text(encoding="utf-8")))
        provider.source_path = source
        return provider

    def quote(self, *, from_city_id: int, to_city_id: int, body_type: str, weight_t: float) -> RateQuote:
        if weight_t != LADDER_TONNAGE_T or body_type != self._body:
            return gap_quote(
                from_city_id=from_city_id,
                to_city_id=to_city_id,
                body_type=body_type,
                weight_t=weight_t,
            )
        row = self._rows.get((from_city_id, to_city_id))
        if row is None:
            return gap_quote(
                from_city_id=from_city_id,
                to_city_id=to_city_id,
                body_type=body_type,
                weight_t=weight_t,
            )
        raw = {
            "Prices": {
                "AveragePrice": row["average_rub_per_km"],
                "UpperPrice": row["upper_rub_per_km"],
                "BottomPrice": row["bottom_rub_per_km"],
            },
            "PricesInRub": {"AveragePrice": row["average_rub"]},
            "Distance": row["distance_km"],
            "WithNDS": False,
        }
        return parse_average_prices(
            raw,
            from_city_id=from_city_id,
            to_city_id=to_city_id,
            body_type=body_type,
            weight_t=weight_t,
            demo=True,
        )

    def lane_quotes(self) -> list[RateQuote]:
        return [
            self.quote(from_city_id=origin, to_city_id=dest, body_type=self._body, weight_t=LADDER_TONNAGE_T)
            for origin, dest in self._rows
        ]
