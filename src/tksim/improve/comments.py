"""Тексты комментариев цикла: итог прогона, эффект правки, новая правка."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from tksim.agents.daily import transitions
from tksim.world.clock import MSK, ensure_msk


def now_msk() -> str:
    return datetime.now(MSK).isoformat(timespec="seconds")


def rub(value: int, *, signed: bool = False) -> str:
    text = f"{abs(value):,}".replace(",", " ")
    if value < 0:
        text = f"−{text}"
    elif signed and value > 0:
        text = f"+{text}"
    return f"{text} ₽"


def when(moment: datetime) -> str:
    return ensure_msk(moment).strftime("%d.%m.%Y %H:%M")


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
) -> dict[str, Any]:
    text = (
        f"Прогон {run}, зерно {seed}, {when(sim_start)}—{when(sim_end)}. "
        f"ТК1: прибыль {rub(profit_rub)}, выручка {rub(revenue_rub)}, расход {rub(cost_rub)}, "
        f"сделок {deals}, гружёных {loaded_km} км, порожних {empty_km} км."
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
) -> dict[str, Any]:
    delta = after_profit - before_profit
    improved = delta > 0
    diff = transitions(before, after, labels)
    verdict = "Результат вырос." if improved else "Результат не вырос."
    streak_bit = "" if improved else f" Подряд без роста: {streak}."
    text = (
        f"Эффект прошлой правки: {diff}. "
        f"Прибыль ТК1 {rub(before_profit)} → {rub(after_profit)} ({rub(delta, signed=True)}). "
        f"{verdict}{streak_bit}"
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
        "changes": change_rows(before, after, labels),
    }


def settings_comment(
    *,
    run: int,
    before: Mapping[str, float],
    after: Mapping[str, float],
    labels: Mapping[str, str],
    reasoning: str,
    applied: bool,
) -> dict[str, Any]:
    if applied:
        diff = transitions(before, after, labels)
        text = f"Новая правка схемы ТК1: {diff}. {reasoning}"
    else:
        text = f"Правка схемы ТК1 не применена: {reasoning}. Числа не менялись."
        diff = "числа прежние"
    return {
        "at": now_msk(),
        "kind": "settings_change",
        "run": run,
        "text": text,
        "applied": applied,
        "reasoning": reasoning,
        "changes": [] if not applied else change_rows(before, after, labels),
        "summary": diff if applied else "числа прежние",
    }


def stop_comment(*, text: str, run: int | None) -> dict[str, Any]:
    return {"at": now_msk(), "kind": "stop", "run": run, "text": text}


def proposal_comment(*, run: int, proposals: list[dict[str, str]], reasoning: str, applied: bool) -> dict[str, Any]:
    """Список идей. В схему не записывается."""
    if not applied:
        text = f"Предложения параметров ТК1 не получены: {reasoning}. В схему ничего не добавлено."
        rows: list[dict[str, str]] = []
    elif not proposals:
        text = f"Предложения параметров ТК1: новых нет. {reasoning} В схему ничего не добавлено."
        rows = []
    else:
        parts = [f"«{item['name']}» — {item['why']}" for item in proposals]
        text = "Предложения параметров ТК1 (не применены): " + "; ".join(parts) + f". {reasoning}"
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
