"""Поле text комментария цикла — русский текст абзацами, без сырого JSON."""

from __future__ import annotations

import json
from datetime import datetime

from tksim.agents.daily import transitions
from tksim.improve.comments import (
    effect_comment,
    json_free,
    proposal_comment,
    run_result_comment,
    settings_comment,
    stop_comment,
)
from tksim.world.clock import MSK

START = datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
END = datetime(2026, 12, 2, 8, 0, tzinfo=MSK)
LABELS = {"concession_step": "шаг уступки", "margin_min": "маржа не ниже"}


def test_run_result_is_russian_paragraphs() -> None:
    row = run_result_comment(
        run=2,
        seed=4,
        sim_start=START,
        sim_end=END,
        profit_rub=1_234_567,
        revenue_rub=2_000_000,
        cost_rub=765_433,
        deals=1280,
        loaded_km=12_400,
        empty_km=860,
    )
    assert row["kind"] == "run_result"
    assert row["profit_rub"] == 1_234_567
    assert row["deals"] == 1280
    text = row["text"]
    assert text == (
        "Прогон 2, зерно 4. С 02.11.2026 08:00 по 02.12.2026 08:00.\n"
        "\n"
        "Прибыль ТК1 — 1 234 567 ₽. Выручка — 2 000 000 ₽, расход — 765 433 ₽.\n"
        "\n"
        "Сделок — 1 280. Гружёный пробег — 12 400 км, порожний — 860 км."
    )
    assert "{" not in text
    assert "\n\n" in text


def test_effect_names_the_change_and_keeps_the_rows() -> None:
    before = {"concession_step": 0.0, "margin_min": 0.0}
    after = {"concession_step": 1.0, "margin_min": 0.0}
    grown = effect_comment(
        run=2,
        before=before,
        after=after,
        labels=LABELS,
        before_profit=1_000_000,
        after_profit=1_200_000,
        streak=0,
    )
    assert grown["improved"] is True
    assert grown["changes"] == [
        {"key": "concession_step", "label": "шаг уступки", "before": 0.0, "after": 1.0}
    ]
    assert "Результат вырос." in grown["text"]
    assert "Шаг уступки — с 0 на 1." in grown["text"]
    assert "\n\n" in grown["text"]
    assert "{" not in grown["text"]
    flat = effect_comment(
        run=4,
        before=after,
        after=after,
        labels=LABELS,
        before_profit=1_200_000,
        after_profit=1_000_000,
        streak=2,
    )
    assert flat["improved"] is False
    assert flat["streak"] == 2
    assert flat["changes"] == []
    assert "Результат не вырос. Подряд без роста: 2." in flat["text"]
    assert "Числа схемы остались прежними." in flat["text"]


def test_settings_text_drops_raw_json_and_keeps_reasoning() -> None:
    before = {"concession_step": 0.0}
    after = {"concession_step": 1.0}
    raw = json.dumps(
        {
            "concession_step": 1,
            "changed": "concession_step",
            "reasoning": "Поднял шаг уступки: много отказов из-за низкой ставки.",
        },
        ensure_ascii=False,
    )
    row = settings_comment(
        run=1,
        before=before,
        after=after,
        labels=LABELS,
        reasoning=raw,
        applied=True,
    )
    assert row["applied"] is True
    assert row["reasoning"] == raw
    assert row["summary"] == transitions(before, after, LABELS)
    assert row["changes"][0]["key"] == "concession_step"
    text = row["text"]
    assert text.startswith("Новая правка схемы ТК1.\n\n")
    assert "Шаг уступки — с 0 на 1." in text
    assert "Поднял шаг уступки: много отказов из-за низкой ставки." in text
    assert "concession_step" not in text
    assert "{" not in text
    assert "}" not in text


def test_settings_refusal_stays_a_sentence() -> None:
    same = {"concession_step": 0.0}
    row = settings_comment(
        run=1,
        before=same,
        after=same,
        labels=LABELS,
        reasoning="обрыв ответа",
        applied=False,
    )
    assert row["applied"] is False
    assert row["changes"] == []
    assert row["summary"] == "числа прежние"
    assert row["reasoning"] == "обрыв ответа"
    assert row["text"] == ("Правка схемы ТК1 не применена. Числа не менялись.\n\nОбрыв ответа.")


def test_fenced_json_does_not_reach_the_human_text() -> None:
    raw = "Модель поясняет так.\n```json\n{\"concession_step\": 1, \"margin_min\": 0}\n```\n"
    assert json_free(raw) == "Модель поясняет так."
    assert "{" not in json_free(raw)


def test_proposals_are_paragraphs_and_are_not_applied() -> None:
    why = json.dumps({"note": "реже ждать в тупике"}, ensure_ascii=False)
    reasoning = json.dumps(
        {"proposals": [{"name": "потолок простоя", "why": why}], "reasoning": "Числа схемы не меняю."},
        ensure_ascii=False,
    )
    row = proposal_comment(
        run=1,
        proposals=[{"name": "потолок простоя", "why": why}],
        reasoning=reasoning,
        applied=True,
    )
    assert row["applied"] is False
    assert row["received"] is True
    assert row["proposals"] == [{"name": "потолок простоя", "why": why}]
    assert row["reasoning"] == reasoning
    text = row["text"]
    assert "Предложения параметров ТК1 не применены." in text
    assert "В схему ничего не добавлено." in text
    assert "«потолок простоя» — реже ждать в тупике." in text
    assert "Числа схемы не меняю." in text
    assert "{" not in text
    assert "concession_step" not in text
    empty = proposal_comment(run=1, proposals=[], reasoning="Новых параметров не вижу.", applied=True)
    assert "не применены" not in empty["text"]
    assert "новых параметров нет" in empty["text"]
    missed = proposal_comment(run=1, proposals=[], reasoning="нет ключа", applied=False)
    assert missed["received"] is False
    assert "не получены" in missed["text"]


def test_stop_keeps_paragraphs() -> None:
    row = stop_comment(
        run=5,
        text=("Стоп: прибыль ТК1 не выросла 3 прогона подряд.\n\nЛучший — прогон 2, прибыль 20 ₽."),
    )
    assert "\n\n" in row["text"]
    assert "не выросла" in row["text"]
    assert row["kind"] == "stop"
