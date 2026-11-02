"""Один съём средних ставок ATI по направлениям сценария (72 между 9 городами).

Сеть подменяется в тестах. Токен в снимок и в текст отчёта не пишется.
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import certifi

from tksim.rates.provider import average_prices_payload
from tksim.rates.quote import parse_average_prices
from tksim.rates.snapshot import snapshot_path
from tksim.rates.token import redact
from tksim.scenario import Scenario

API_HOST = "https://api.ati.su"
API_PATH = "/priceline/license/v1/average_prices"
MSK = ZoneInfo("Europe/Moscow")
RETRYABLE = {429, 500, 502, 503, 504}
FATAL = {401, 403}
ATTEMPTS = 4

Transport = Callable[[str, dict[str, Any]], tuple[int, dict[str, Any] | None]]
Sleep = Callable[[float], None]
Progress = Callable[[int, int, int, int], None]


class AuthError(RuntimeError):
    pass


class LimitError(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def msk_today() -> str:
    return datetime.now(MSK).date().isoformat()


def directions(scenario: Scenario) -> list[tuple[int, int]]:
    ids = [city.city_id for city in scenario.cities]
    return [(origin, dest) for origin in ids for dest in ids if origin != dest]


def flatten_average_prices(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Последний период из Data[] плюс Distance и WithNDS с корня ответа."""
    data = raw.get("Data")
    if not isinstance(data, list):
        return None
    chosen: dict[str, Any] | None = None
    for item in data:
        if not isinstance(item, dict):
            continue
        if chosen is None or str(item.get("DateTo") or "") >= str(chosen.get("DateTo") or ""):
            chosen = item
    if chosen is None:
        return None
    return {
        "Prices": chosen.get("Prices"),
        "PricesInRub": chosen.get("PricesInRub"),
        "Distance": raw.get("Distance"),
        "WithNDS": raw.get("WithNDS"),
    }


def urllib_transport(token: str) -> Transport:
    # Frameworks Python на macOS часто без корневых CA; certifi уже в зависимостях.
    context = ssl.create_default_context(cafile=certifi.where())

    def post(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        request = urllib.request.Request(
            API_HOST + path,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30, context=context) as response:
                return response.status, _json_object(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, _json_object(exc.read())

    return post


def capture(
    scenario: Scenario,
    *,
    transport: Transport,
    secret: str,
    captured_on: str | None = None,
    sleep: Sleep = lambda _seconds: None,
    attempts: int = ATTEMPTS,
    progress: Progress | None = None,
) -> tuple[dict[str, Any], str]:
    when = captured_on or msk_today()
    lanes: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    pairs = directions(scenario)
    total = len(pairs)
    limit_reason: str | None = None
    for index, (origin, dest) in enumerate(pairs, start=1):
        if limit_reason is not None:
            missing.append(_miss(origin, dest, limit_reason))
            if progress is not None:
                progress(index, total, len(lanes), len(missing))
            continue
        try:
            raw, reason = _fetch(transport, origin, dest, sleep=sleep, attempts=attempts, secret=secret)
        except LimitError as exc:
            limit_reason = redact(exc.reason, secret)
            missing.append(_miss(origin, dest, limit_reason))
            if progress is not None:
                progress(index, total, len(lanes), len(missing))
            continue
        if raw is None:
            missing.append(_miss(origin, dest, reason or "нет ответа"))
            if progress is not None:
                progress(index, total, len(lanes), len(missing))
            continue
        flat = flatten_average_prices(raw)
        if flat is None:
            missing.append(_miss(origin, dest, "нет данных по направлению"))
            if progress is not None:
                progress(index, total, len(lanes), len(missing))
            continue
        if flat.get("WithNDS") is True:
            missing.append(_miss(origin, dest, "ответ с НДС"))
            if progress is not None:
                progress(index, total, len(lanes), len(missing))
            continue
        quote = parse_average_prices(
            flat,
            from_city_id=origin,
            to_city_id=dest,
            body_type="tent",
            weight_t=20,
            demo=False,
        )
        if quote.average_rub is None:
            missing.append(_miss(origin, dest, "нет средней в рублях"))
            if progress is not None:
                progress(index, total, len(lanes), len(missing))
            continue
        lanes.append(
            {
                "from_city_id": origin,
                "to_city_id": dest,
                "average_rub_per_km": quote.average_rub_per_km,
                "upper_rub_per_km": quote.upper_rub_per_km,
                "bottom_rub_per_km": quote.bottom_rub_per_km,
                "average_rub": quote.average_rub,
                "distance_km": quote.distance_km,
            }
        )
        if progress is not None:
            progress(index, total, len(lanes), len(missing))
    document = {
        "demo": False,
        "source": "average_prices",
        "vat_basis": "without_vat",
        "body_type": "tent",
        "tonnage_t": 20,
        "volume_m3": 82,
        "captured_on": when,
        "note": "POST /priceline/license/v1/average_prices, 20 т, тент, без НДС. 82 м³ — объём машины сценария, в запрос API не входит.",
        "lanes": lanes,
        "missing": missing,
    }
    return document, _report(scenario, document)


def write_snapshot(directory: Path, document: dict[str, Any]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = snapshot_path(directory, str(document["captured_on"]))
    payload = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(payload, encoding="utf-8")
    temporary.replace(path)
    return path


def _fetch(
    transport: Transport,
    origin: int,
    dest: int,
    *,
    sleep: Sleep,
    attempts: int,
    secret: str,
) -> tuple[dict[str, Any] | None, str | None]:
    body = average_prices_payload(from_city_id=origin, to_city_id=dest, body_type="tent")
    delay = 2.0
    reason = "сеть"
    for attempt in range(attempts):
        try:
            status, payload = transport(API_PATH, body)
        except (OSError, urllib.error.URLError):
            status, payload = 0, None
        if status == 200 and isinstance(payload, dict):
            return payload, None
        reason = redact(_reason(payload, status), secret)
        if status in FATAL:
            raise AuthError(reason)
        if attempt == attempts - 1:
            if status == 429:
                raise LimitError(reason)
            return None, reason
        if status in RETRYABLE or status == 0:
            sleep(delay)
            delay *= 2
            continue
        return None, reason
    return None, reason


def _reason(payload: dict[str, Any] | None, status: int) -> str:
    if isinstance(payload, dict):
        for key in ("reason", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if status == 0:
        return "сеть"
    return f"HTTP {status}"


def _miss(origin: int, dest: int, reason: str) -> dict[str, Any]:
    return {"from_city_id": origin, "to_city_id": dest, "reason": reason}


def _city(scenario: Scenario, city_id: int) -> str:
    for city in scenario.cities:
        if city.city_id == city_id:
            return f"{city.sim_code}/{city.city_id}"
    return str(city_id)


def _report(scenario: Scenario, document: dict[str, Any]) -> str:
    lanes = document["lanes"]
    missing = document["missing"]
    lines = [
        f"Снимок {document['captured_on']}: {len(lanes)} направлений, пропущено {len(missing)}.",
    ]
    if missing:
        lines.append("Пропущены:")
        for row in missing:
            lines.append(
                f"  {_city(scenario, row['from_city_id'])} → {_city(scenario, row['to_city_id'])}: {row['reason']}"
            )
    return "\n".join(lines)


def _json_object(raw: bytes) -> dict[str, Any] | None:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None
