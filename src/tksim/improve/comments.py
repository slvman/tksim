"""Тексты комментариев цикла: итог прогона, эффект правки, новая правка.

Поле ``text`` читает человек: обычный русский, абзацами. Числа, список правок,
предложения и исходный ``reasoning`` остаются в своих полях. Сырой JSON в ``text``
не пишется.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from tksim.agents.daily import format_param, transitions
from tksim.world.clock import MSK, ensure_msk

_PROSE_FIRST = ("reasoning", "why", "text", "comment", "explanation", "note", "summary")


def now_msk() -> str:
    return datetime.now(MSK).isoformat(timespec="seconds")


def rub(value: int, *, signed: bool = False) -> str:
    text = f"{abs(value):,}".replace(",", " ")
    if value < 0:
        text = f"−{text}"
    elif signed and value > 0:
        text = f"+{text}"
    return f"{text} ₽"


def grouped(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def when(moment: datetime) -> str:
    return ensure_msk(moment).strftime("%d.%m.%Y %H:%M")


def paragraphs(*parts: str) -> str:
    blocks = [part.strip() for part in parts if part and part.strip()]
    return "\n\n".join(blocks)


def json_free(raw: str) -> str:
    """Обычный текст. Объект JSON заменяется его фразами и в текст не попадает."""
    text = _without_fences(raw).strip()
    if not text:
        return ""
    pieces: list[str] = []
    cursor = 0
    found = False
    length = len(text)
    while cursor < length:
        start = _next_container(text, cursor)
        if start is None:
            pieces.append(text[cursor:])
            break
        end = _json_span(text, start)
        if end is None:
            pieces.append(text[cursor : start + 1])
            cursor = start + 1
            continue
        value = _loads_container(text[start:end])
        if value is None:
            pieces.append(text[cursor : start + 1])
            cursor = start + 1
            continue
        found = True
        pieces.append(text[cursor:start])
        pieces.extend(_phrases(value))
        cursor = end
    if not found:
        return _tidy(text)
    kept = [_tidy(piece) for piece in pieces if piece.strip()]
    return "\n\n".join(kept)


def change_rows(
    before: Mapping[str, float],
    after: Mapping[str, float],
    labels: Mapping[str, str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key, value in after.items():
        old = float(before.get(key, value))
        new = float(value)
        if old != new:
            rows.append({"key": key, "label": labels.get(key, key), "before": old, "after": new})
    return rows


def run_result_comment(
    *,
    run: int,
    seed: int,
    sim_start: datetime,
    sim_end: datetime,
    profit_rub: int,
    revenue_rub: int,
    cost_rub: int,
    deals: int,
    loaded_km: int,
    empty_km: int,
    company: str = "ТК1",
    profit_label: str = "Прибыль",
    mileage: bool = True,
) -> dict[str, Any]:
    if mileage:
        activity = (
            f"Сделок — {grouped(deals)}. "
            f"Гружёный пробег — {grouped(loaded_km)} км, порожний — {grouped(empty_km)} км."
        )
    else:
        activity = f"Сделок — {grouped(deals)}."
    text = paragraphs(
        f"Прогон {run}, зерно {seed}. С {when(sim_start)} по {when(sim_end)}.",
        (
            f"{profit_label} {company} — {rub(profit_rub)}. "
            f"Выручка — {rub(revenue_rub)}, расход — {rub(cost_rub)}."
        ),
        activity,
    )
    return {
        "at": now_msk(),
        "kind": "run_result",
        "run": run,
        "text": text,
        "profit_rub": profit_rub,
        "revenue_rub": revenue_rub,
        "cost_rub": cost_rub,
        "deals": deals,
        "loaded_km": loaded_km,
        "empty_km": empty_km,
    }


def effect_comment(
    *,
    run: int,
    before: Mapping[str, float],
    after: Mapping[str, float],
    labels: Mapping[str, str],
    before_profit: int,
    after_profit: int,
    streak: int,
    company: str = "ТК1",
    profit_label: str = "Прибыль",
) -> dict[str, Any]:
    delta = after_profit - before_profit
    improved = delta > 0
    rows = change_rows(before, after, labels)
    verdict = "Результат вырос." if improved else f"Результат не вырос. Подряд без роста: {streak}."
    text = paragraphs(
        "Эффект прошлой правки.",
        (
            f"{profit_label} {company} была {rub(before_profit)}, стала {rub(after_profit)}. "
            f"Разница {rub(delta, signed=True)}."
        ),
        verdict,
        _change_block(rows),
    )
    return {
        "at": now_msk(),
        "kind": "change_effect",
        "run": run,
        "text": text,
        "before_profit_rub": before_profit,
        "after_profit_rub": after_profit,
        "improved": improved,
        "streak": streak,
        "changes": rows,
    }


def settings_comment(
    *,
    run: int,
    before: Mapping[str, float],
    after: Mapping[str, float],
    labels: Mapping[str, str],
    reasoning: str,
    applied: bool,
    company: str = "ТК1",
) -> dict[str, Any]:
    note = _as_prose(json_free(reasoning))
    if applied:
        rows = change_rows(before, after, labels)
        summary = transitions(before, after, labels)
        text = paragraphs(f"Новая правка схемы {company}.", _change_block(rows), note)
    else:
        rows = []
        summary = "числа прежние"
        text = paragraphs(f"Правка схемы {company} не применена. Числа не менялись.", note)
    return {
        "at": now_msk(),
        "kind": "settings_change",
        "run": run,
        "text": text,
        "applied": applied,
        "reasoning": reasoning,
        "changes": rows,
        "summary": summary,
    }


def stop_comment(*, text: str, run: int | None) -> dict[str, Any]:
    shown = json_free(text)
    return {"at": now_msk(), "kind": "stop", "run": run, "text": shown or text.strip()}


def proposal_comment(
    *,
    run: int,
    proposals: list[dict[str, str]],
    reasoning: str,
    applied: bool,
    company: str = "ТК1",
) -> dict[str, Any]:
    """Список идей. В схему не записывается."""
    note = _as_prose(json_free(reasoning))
    if not applied:
        text = paragraphs(f"Предложения параметров {company} не получены. В схему ничего не добавлено.", note)
        rows: list[dict[str, str]] = []
    elif not proposals:
        text = paragraphs("Предложений новых параметров нет. В схему ничего не добавлено.", note)
        rows = []
    else:
        lines = [_proposal_line(item) for item in proposals]
        text = paragraphs(
            f"Предложения параметров {company} не применены. В схему ничего не добавлено.",
            "\n".join(lines),
            note,
        )
        rows = proposals
    return {
        "at": now_msk(),
        "kind": "parameter_proposals",
        "run": run,
        "text": text,
        "applied": False,
        "received": applied,
        "proposals": rows,
        "reasoning": reasoning,
    }


def _change_block(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "Числа схемы остались прежними."
    lines = [
        (
            f"{_lead(str(row['label']))} — с {format_param(float(row['before']))} "
            f"на {format_param(float(row['after']))}."
        )
        for row in rows
    ]
    return "В схеме изменилось следующее.\n" + "\n".join(lines)


def _lead(label: str) -> str:
    if label and label[0].islower():
        return label[0].upper() + label[1:]
    return label


def _as_prose(note: str) -> str:
    """Абзац для человека: с заглавной и с точкой. Пустая строка остаётся пустой."""
    blocks: list[str] = []
    for block in note.split("\n\n"):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        first = lines[0]
        if first[0].islower():
            first = first[0].upper() + first[1:]
        if first[-1] not in ".!?…":
            first = f"{first}."
        blocks.append("\n".join([first, *lines[1:]]))
    return "\n\n".join(blocks)


def _proposal_line(item: Mapping[str, str]) -> str:
    name = _one_line(json_free(item["name"])) or "без названия"
    why = _one_line(json_free(item["why"]))
    if not why:
        return f"«{name}»."
    if why[-1] not in ".!?…":
        why = f"{why}."
    return f"«{name}» — {why}"


def _one_line(text: str) -> str:
    return " ".join(part.strip() for part in text.splitlines() if part.strip())


def _without_fences(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith("```"))


def _tidy(text: str) -> str:
    cleaned: list[str] = []
    blank = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            blank = bool(cleaned)
            continue
        if blank:
            cleaned.append("")
        blank = False
        cleaned.append(line)
    return "\n".join(cleaned).strip()


def _next_container(text: str, cursor: int) -> int | None:
    brace = text.find("{", cursor)
    bracket = text.find("[", cursor)
    indexes = [index for index in (brace, bracket) if index != -1]
    if not indexes:
        return None
    return min(indexes)


def _json_span(text: str, start: int) -> int | None:
    if text[start] not in "{[":
        return None
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            continue
        if char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                return index + 1
            if depth < 0:
                return None
    return None


def _loads_container(text: str) -> Any | None:
    if len(text) < 2 or text[0] not in "{[":
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(value, dict | list):
        return value
    return None


def _has_cyrillic(text: str) -> bool:
    return any("а" <= char <= "я" or "А" <= char <= "Я" or char in "ёЁ" for char in text)


def _phrases(value: Any) -> list[str]:
    found: list[str] = []
    _collect(value, found)
    unique: list[str] = []
    seen: set[str] = set()
    for item in found:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def _collect(value: Any, found: list[str]) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        nested = _loads_container(stripped)
        if nested is not None:
            _collect(nested, found)
            return
        if "{" in stripped or "[" in stripped:
            inner = json_free(stripped)
            if inner and _has_cyrillic(inner) and not _loads_container(inner):
                found.append(inner)
            return
        if _has_cyrillic(stripped):
            found.append(stripped)
        return
    if isinstance(value, dict):
        keys = [key for key in _PROSE_FIRST if key in value]
        keys.extend(key for key in value if key not in _PROSE_FIRST)
        for key in keys:
            item = value[key]
            if item is None or isinstance(item, bool | int | float):
                continue
            _collect(item, found)
        return
    if isinstance(value, list):
        for item in value:
            if item is None or isinstance(item, bool | int | float):
                continue
            _collect(item, found)
