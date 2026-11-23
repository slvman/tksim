"""Ценность города по ожидаемой ставке ТК, а не по самой средней ATI.

Средняя ATI — база цены груза, а не выручка ТК. Как устроена цена и сколько берёт экспедитор,
ТК не знает: она видит только, по какой ставке закрылись её собственные сделки. Поэтому
ценность города считается по средней × доля. Доля начинается с единицы и уточняется по своим
сделкам ТК: отношение «ставка ТК / средняя ATI направления».
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from test_carrier_algorithm import _use
from test_exit_outlook import _flat, _provider
from test_margin_page import POSITIONS_RUNNER, STATIC, needs_node
from tksim.agents.rules import RATE_PRIOR_DEALS, expected_rate_factor
from tksim.algorithm import (
    DEFAULT_ALGORITHM,
    VERSION,
    default_document,
    parse_algorithm,
    upgrade_document,
    upgrade_notes,
)
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.web.margin import build_margin_model
from tksim.world.engine import WorldEngine


def _world(engine: WorldEngine, *, expected: bool = True) -> WorldSim:
    """Эксп1 торгуется только с ТК1; ценность города — по ожидаемой ставке, поправка на ожидание выключена."""
    document = default_document()
    document["params"].update(position_value_share_pct=100.0, position_expected_rate=expected)
    _use(engine, "ТК1", document, keep=("position_expected_rate",))
    sim = WorldSim(engine, _provider(engine.scenario), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    return sim


# --- Чистые функции ---


def test_deals_pull_the_factor_from_the_average_to_the_fact() -> None:
    assert RATE_PRIOR_DEALS == 20
    # Своих сделок нет — ожидаемая ставка и есть средняя ATI.
    assert expected_rate_factor(0, 0.0) == 1
    # Двадцать сделок по 0,8 средней: средняя и факт весят поровну.
    assert expected_rate_factor(20, 20 * 0.8) == pytest.approx(0.9)
    # После двухсот сделок от средней остаётся одиннадцатая часть.
    assert expected_rate_factor(200, 200 * 0.8) == pytest.approx((20 + 160) / 220)
    # Одна сделка долю почти не двигает.
    assert expected_rate_factor(1, 0.5) == pytest.approx(20.5 / 21)
    # Выше средней доля тоже уходит.
    assert expected_rate_factor(20, 20 * 1.1) == pytest.approx(1.05)


# --- Что знает прогон ---


def test_factor_starts_at_the_average_and_ignores_the_market_settings(engine: WorldEngine) -> None:
    """Без своих сделок доля — единица: настроек потока грузов и чужой маржи ТК не знает."""
    sim = _world(engine)
    assert sim._rate_factor("ТК1") == 1
    cargo = engine.scenario.cargo
    engine.scenario = replace(engine.scenario, cargo=replace(cargo, carrier_per_day=0, shared_per_day=0))
    assert sim._rate_factor("ТК1") == 1


def test_own_deals_refine_the_factor_and_the_city_values(engine: WorldEngine) -> None:
    plain = dict(_world(engine, expected=False)._position_values("ТК1"))
    sim = _world(engine)
    assert sim._company("ТК1").flow.params.position_expected_rate is True
    now = engine.clock.now
    # Пока своих сделок нет, ценность городов та же, что по средней ATI.
    assert sim._position_values("ТК1") == plain
    average = sim._lane_average("msk", "kzn")
    assert average is not None and average > 0
    trucks = sim._company_trucks("ТК1")
    # Три сделки ТК1 по половине средней: ТК ждёт получить меньше средней.
    for index, truck in enumerate(trucks[:3]):
        cargo = _flat(now, cargo_id=f"C-{index}", price_rub=average / 2)
        sim.add_cargo(cargo)
        plan = plan_trip(engine, truck, cargo)
        assert plan is not None
        shift = sim.carrier._leg_shift("ТК1", plan)
        assert sim._commit(plan, kind="carriage", customer="Эксп1", rate=average / 2, offer_id=None)
        # Сделка уточняет ожидаемую ставку, но хранит оценку, сделанную до этого уточнения.
        assert sim.deals[cargo.cargo_id].position_rub == shift
    assert sim._rate_seen["ТК1"] == (3, pytest.approx(1.5))
    factor = sim._rate_factor("ТК1")
    assert factor == round(expected_rate_factor(3, 1.5), 2) < 1
    # Ценность города пересчитана по новой доле: каждый город дешевле.
    values = sim._position_values("ТК1")
    assert set(values) == set(plain)
    assert all(values[city] < plain[city] for city in values)
    # Флаг выключен — доля 1, ценность города считается по средней ATI, что бы ни говорили сделки.
    document = default_document()
    document["params"].update(position_value_share_pct=100.0, position_expected_rate=False)
    _use(engine, "ТК1", document, keep=("position_expected_rate",))
    assert sim._rate_factor("ТК1") == 1
    assert sim._position_values("ТК1") == plain
    # Чужие сделки на оценку ТК1 не влияют, а у ТК2 свой опыт и свой флаг.
    assert "ТК2" not in sim._rate_seen and sim._rate_factor("ТК2") == 1


def test_deal_on_a_lane_without_an_average_teaches_nothing(engine: WorldEngine) -> None:
    document = default_document()
    document["params"].update(position_value_share_pct=100.0)
    _use(engine, "ТК1", document, keep=("position_expected_rate",))
    sim = WorldSim(engine, _provider(engine.scenario, origins=("kzn",)), seed=3)
    now = engine.clock.now
    assert sim._lane_average("msk", "kzn") is None
    cargo = _flat(now, cargo_id="C-BLIND", price_rub=30_000)
    sim.add_cargo(cargo)
    plan = plan_trip(engine, sim._company_trucks("ТК1")[0], cargo)
    assert plan is not None
    assert sim._commit(plan, kind="carriage", customer="Эксп1", rate=30_000, offer_id=None)
    assert "ТК1" not in sim._rate_seen
    assert sim._rate_factor("ТК1") == 1


@needs_node
def test_margin_page_explains_city_values_by_the_expected_rate(tmp_path: Path, engine: WorldEngine) -> None:
    """Страница «Распределение маржи» раскладывает ценность города по той же ставке, что и прогон."""
    sim = _world(engine)
    now = engine.clock.now
    average = sim._lane_average("msk", "kzn")
    assert average is not None
    for index, truck in enumerate(sim._company_trucks("ТК1")[:3]):
        cargo = _flat(now, cargo_id=f"C-{index}", price_rub=average / 2)
        sim.add_cargo(cargo)
        plan = plan_trip(engine, truck, cargo)
        assert plan is not None
        assert sim._commit(plan, kind="carriage", customer="Эксп1", rate=average / 2, offer_id=None)
    factor = sim._rate_factor("ТК1")
    assert factor < 1
    model = build_margin_model(sim)
    carriers = {row["id"]: row for row in model["positions"]["carriers"]}
    assert carriers["ТК1"]["rate_factor"] == factor
    assert carriers["ТК2"]["rate_factor"] == 1
    assert carriers["ТК1"]["values"] == {
        city["code"]: sim._position_values("ТК1").get(city["code"]) for city in model["cities"]
    }

    script = tmp_path / "positions.js"
    script.write_text(POSITIONS_RUNNER, encoding="utf-8")
    data = tmp_path / "positions.json"
    cases = [{"carrier": carrier, "from": "msk", "to": "kzn"} for carrier in ("ТК1", "ТК2")]
    data.write_text(json.dumps({"model": model, "cases": cases}), encoding="utf-8")
    completed = subprocess.run(
        ["node", str(script), str(STATIC), str(data)], capture_output=True, text=True, check=False, timeout=60
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    own, other = json.loads(completed.stdout)
    lane = next(row for row in model["lanes"] if (row["from"], row["to"]) == ("msk", "kzn"))
    horizon = model["positions"]["horizon"]
    # ТК1 ждёт меньше средней: прибыль плеча на странице — по её ожидаемой ставке.
    assert own["profit"] == pytest.approx(lane["average_rub"] * factor - own["loaded"])
    assert own["load"] == pytest.approx(own["profit"] + horizon * carriers["ТК1"]["estimates"]["kzn"])
    # У ТК2 своих сделок нет: её числа — по самой средней ATI.
    assert other["profit"] == pytest.approx(lane["average_rub"] - other["loaded"])


# --- Флаг схемы и сохранённые файлы ---


def test_flag_is_a_scheme_parameter_and_starts_on() -> None:
    assert DEFAULT_ALGORITHM.params.position_expected_rate is True
    document = default_document()
    document["params"]["position_expected_rate"] = False
    assert parse_algorithm(document).params.position_expected_rate is False


def test_file_saved_before_the_flag_gets_it_and_says_so() -> None:
    """Файл версии 13 флага не знал: при чтении он записывается явно, и журнал об этом говорит."""
    old = default_document()
    old["version"] = 13
    del old["params"]["position_expected_rate"]
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    assert upgraded["params"]["position_expected_rate"] is True
    assert upgraded["nodes"] == old["nodes"] and upgraded["edges"] == old["edges"]
    assert parse_algorithm(upgraded) == DEFAULT_ALGORITHM
    notes = upgrade_notes(old)
    assert len(notes) == 1
    assert notes[0].startswith("Включён флаг «Ценность города по ожидаемой ставке ТК».")
    assert "выключить флаг" in notes[0]
    # Исходный документ не тронут.
    assert "position_expected_rate" not in old["params"] and old["version"] == 13
    # Флаг, уже записанный в старый файл, остаётся как есть, и говорить не о чем.
    own = dict(old, params=dict(old["params"], position_expected_rate=False))
    assert upgrade_document(own)["params"]["position_expected_rate"] is False
    assert upgrade_notes(own) == []
    # Файл нынешней версии молчит.
    assert upgrade_notes(default_document()) == [] and upgrade_notes(upgraded) == []
