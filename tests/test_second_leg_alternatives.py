"""Второе плечо круга: сравнение с альтернативами вместо относительной прибавки 20 %.

Прежде второе плечо обязано было поднять прибыль круга на 20 % прибыли первого. Правило зависело
от порядка плеч: пара с прибылью 10 и 1 тыс. ₽ отвергалась, та же пара в обратном порядке —
принималась. Теперь второе плечо берётся, если оно не хуже альтернатив — остаться ждать другой
груз в городе выгрузки первого плеча или уехать оттуда порожняком: его ставка с поправкой на
ценность города покрывает его себестоимость. Процент остался дополнительным ограничением ТК,
по умолчанию 0.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from conftest import with_second_leg_lift
from test_company_settings import _body
from test_exit_outlook import _back, _own_cargo, _world
from tksim.agents.rules import (
    SECOND_LEG_PROFIT_LIFT_PCT,
    minimum_second_leg_rate,
    round_pair_allowed,
    second_leg_lifts_profit,
)
from tksim.algorithm import BLOCKS
from tksim.scenario import load_scenario
from tksim.web.app import create_app
from tksim.web.company_settings import overlay_notes
from tksim.world.engine import WorldEngine

# Пример из разбора: себестоимость плеч по 50 тыс. ₽, прибыль 10 и 1 тыс. ₽, общая маржа 11 %.
COST = 50_000
RICH = COST + 10_000
THIN = COST + 1_000


def test_builtin_rule_does_not_depend_on_the_order_of_the_legs() -> None:
    assert SECOND_LEG_PROFIT_LIFT_PCT == 0
    # Оба порядка проходят: второе плечо в плюсе, общая маржа выше порога.
    assert round_pair_allowed(RICH, THIN, COST, COST)
    assert round_pair_allowed(THIN, RICH, COST, COST)
    # С прежними 20 % порядок «10, затем 1» отвергался, обратный — принимался.
    assert not round_pair_allowed(RICH, THIN, COST, COST, lift_pct=20)
    assert round_pair_allowed(THIN, RICH, COST, COST, lift_pct=20)


def test_second_leg_must_not_be_worse_than_the_alternatives() -> None:
    """Ставка с поправкой ниже себестоимости — остаться в городе выгрузки первого плеча выгоднее."""
    assert round_pair_allowed(RICH, COST, COST, COST)
    assert not round_pair_allowed(RICH, COST - 1, COST, COST)
    assert second_leg_lifts_profit(RICH, COST, COST, COST)
    assert not second_leg_lifts_profit(RICH, COST - 1, COST, COST)
    # Наименьшая ставка второго плеча — его себестоимость, какой бы ни была прибыль первого.
    assert minimum_second_leg_rate(RICH, COST, COST) == COST
    assert minimum_second_leg_rate(COST + 40_000, COST, COST) == COST
    # Первое плечо может быть ниже себестоимости, если круг в целом выше порога: порядок хода
    # здесь важен по делу — от второго плеча ещё можно отказаться, от первого уже нет.
    assert round_pair_allowed(COST - 2_000, COST + 13_000, COST, COST)
    assert not round_pair_allowed(COST + 13_000, COST - 2_000, COST, COST)


def test_lift_stays_as_an_extra_constraint_of_the_carrier(engine: WorldEngine) -> None:
    sim = _world(engine)
    # Во встроенном сценарии прибавки нет ни у одной ТК.
    carriers = [company for company in load_scenario().companies if company.kind == "carrier"]
    assert carriers and all(company.second_leg_profit_lift_pct == 0 for company in carriers)
    assert sim.carrier._pair_limits("ТК1")[1] == 0
    trip = _own_cargo(sim)
    trip.price_rub = 11_200.0
    sim._settle()
    home = _back(engine.clock.now, price_rub=20_000)
    sim.add_cargo(home)
    # Взятый рейс принёс 1 200 ₽. Обратное плечо без прибавки — от своей себестоимости.
    assert sim.carrier._min_rate("ТК1", home) == 10_000
    # ТК включила прибавку 20 %: к себестоимости ещё 240 ₽.
    with_second_leg_lift(engine, "ТК1", 20.0)
    assert sim.carrier._pair_limits("ТК1")[1] == 20
    assert sim.carrier._min_rate("ТК1", home) == 10_240


def test_scheme_block_says_what_it_compares() -> None:
    block = BLOCKS["lifts_round_profit"]
    assert block.title == "Второе плечо не хуже альтернатив?"
    assert "другой груз" in block.hint and "ожидание" in block.hint and "порожний выезд" in block.hint
    assert "по умолчанию 0" in block.hint


def test_saved_lift_is_named_in_the_run_journal(tmp_path: Path) -> None:
    """Сохранённая прибавка действует сверх нового правила, и прогон говорит об этом словами."""
    path = tmp_path / "company_settings.json"
    assert overlay_notes(path) == []
    path.write_text(json.dumps({"ТК1": {"second_leg_profit_lift_pct": 20.0}, "ТК2": {}}), encoding="utf-8")
    notes = overlay_notes(path)
    assert len(notes) == 1
    assert notes[0].startswith("Настройки ТК1: сохранена «Прибавка второго плеча» 20 %.")
    assert "не хуже альтернатив" in notes[0] and "поставить 0" in notes[0]
    path.write_text(json.dumps({"ТК1": {"second_leg_profit_lift_pct": 0}}), encoding="utf-8")
    assert overlay_notes(path) == []
    path.write_text("{", encoding="utf-8")
    assert overlay_notes(path) == []

    saved = tmp_path / "companies.json"
    app = create_app(db_path=tmp_path / "lift.sqlite", seed=4, autostart=False, company_settings_path=saved)
    with TestClient(app) as client:
        body = _body(client, "ТК1")
        assert body["second_leg_profit_lift_pct"] == 0
        body["second_leg_profit_lift_pct"] = 20
        assert client.post("/api/companies/ТК1/settings", json=body).status_code == 200
    again = create_app(db_path=tmp_path / "again.sqlite", seed=4, autostart=False, company_settings_path=saved)
    with TestClient(again) as client:
        session = client.app.state.session
        assert session.sim._company("ТК1").second_leg_profit_lift_pct == 20
        notes = [row["title"] for row in session.journal if row["detail"].get("scheme_upgrade")]
        assert [note for note in notes if "Прибавка второго плеча" in note] == [
            next(note for note in overlay_notes(saved))
        ]
