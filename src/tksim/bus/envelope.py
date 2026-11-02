"""Конверт ETK/1 последней строкой текста. Нет валидного конверта — только журнал."""

from __future__ import annotations

import json
from typing import Any

PREFIX = "ETK/1 "


def render(text: str, envelope: dict[str, Any]) -> str:
    body = text.rstrip("\n")
    line = PREFIX + json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"{body}\n{line}"


def parse(text: str) -> dict[str, Any] | None:
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines or not lines[-1].startswith(PREFIX):
        return None
    try:
        payload = json.loads(lines[-1][len(PREFIX) :])
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or "type" not in payload or "run" not in payload:
        return None
    return payload
