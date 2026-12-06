"""Файл снимка средних ставок и выбор источника для симулятора.

Боевой снимок — `data/average_prices_ГГГГ-ММ-ДД.json`, `demo` строго false.
Нет такого файла — демо-фикстура. Цифры demo и снимка не смешиваются.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from tksim.rates.provider import FixtureRateProvider, RateProvider
from tksim.rates.quote import LADDER_TONNAGE_T, RateQuote, gap_quote, parse_average_prices
from tksim.resources import resource_path, runtime_dir

DATE_NAME = re.compile(r"average_prices_(\d{4}-\d{2}-\d{2})\.json$")
DEMO_FIXTURE = resource_path("average_prices_demo.json")


def repo_root() -> Path:
    return runtime_dir()


def data_dir(root: Path | None = None) -> Path:
    return (root or repo_root()) / "data"


def snapshot_path(directory: Path, captured_on: str) -> Path:
    if not DATE_NAME.fullmatch(f"average_prices_{captured_on}.json"):
        raise ValueError("captured_on must be YYYY-MM-DD")
    return directory / f"average_prices_{captured_on}.json"


def latest_snapshot_path(directory: Path | None = None) -> Path | None:
    folder = directory or data_dir()
    if not folder.is_dir():
        return None
    found = [path for path in folder.glob("average_prices_*.json") if DATE_NAME.search(path.name)]
    if not found:
        return None
    return max(found, key=lambda path: path.name)


class SnapshotRateProvider(RateProvider):
    def __init__(self, document: dict[str, Any]) -> None:
        if document.get("demo") is not False:
            raise ValueError("rate snapshot must not be demo")
        if document.get("source") != "average_prices":
            raise ValueError("rate snapshot source must be average_prices")
        if document.get("vat_basis") != "without_vat":
            raise ValueError("rate snapshot must be without_vat")
        captured = str(document.get("captured_on") or "")
        if DATE_NAME.fullmatch(f"average_prices_{captured}.json") is None:
            raise ValueError("rate snapshot needs captured_on YYYY-MM-DD")
        if document.get("body_type") != "tent":
            raise ValueError("rate snapshot body must be tent")
        if document.get("tonnage_t") != LADDER_TONNAGE_T:
            raise ValueError("rate snapshot tonnage must be 20")
        self.demo = False
        self.captured_on = captured
        self.source_path: Path | None = None
        self._body = "tent"
        self._rows: dict[tuple[int, int], dict[str, Any]] = {}
        for row in document["lanes"]:
            key = (int(row["from_city_id"]), int(row["to_city_id"]))
            self._rows[key] = row

    @classmethod
    def from_path(cls, path: Path | str) -> SnapshotRateProvider:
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
                "AveragePrice": row.get("average_rub_per_km"),
                "UpperPrice": row.get("upper_rub_per_km"),
                "BottomPrice": row.get("bottom_rub_per_km"),
            },
            "PricesInRub": {"AveragePrice": row.get("average_rub")},
            "Distance": row.get("distance_km"),
            "WithNDS": False,
        }
        return parse_average_prices(
            raw,
            from_city_id=from_city_id,
            to_city_id=to_city_id,
            body_type=body_type,
            weight_t=weight_t,
            demo=False,
        )

    def lane_quotes(self) -> list[RateQuote]:
        return [
            self.quote(from_city_id=origin, to_city_id=dest, body_type=self._body, weight_t=LADDER_TONNAGE_T)
            for origin, dest in self._rows
        ]


def open_default_provider(directory: Path | None = None) -> RateProvider:
    path = latest_snapshot_path(directory)
    if directory is None:
        bundled = latest_snapshot_path(resource_path("data"))
        if bundled is not None and (path is None or bundled.name > path.name):
            path = bundled
    if path is None:
        provider = FixtureRateProvider.from_path(DEMO_FIXTURE)
        provider.demo = True
        provider.captured_on = None
        return provider
    return SnapshotRateProvider.from_path(path)


def rates_status(provider: RateProvider) -> dict[str, Any]:
    demo = bool(getattr(provider, "demo", False))
    captured = getattr(provider, "captured_on", None)
    if demo:
        return {"kind": "demo", "label": "демо-ставки", "captured_on": None}
    if captured:
        return {"kind": "average_prices", "label": f"снимок ATI {captured}", "captured_on": captured}
    return {"kind": "gap", "label": "ставок нет", "captured_on": None}
