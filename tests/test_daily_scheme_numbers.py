"""Дневной агент оперирует числами схемы компании: теми же, что на странице алгоритма.

Набор берётся из схемы, новые числа действуют с утра и записываются в сохранённый вариант ТК.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from conftest import LOGIC_ALGORITHM
from test_daily_parameters import MORNING, SCHEME_KEYS, SECOND, Script, _json, _world
from test_phase1_sim import _cargo
from tksim.agents.daily import (
    DEFAULT_INHERITED,
    DailyParameterAgent,
    build_prompt,
    company_numbers,
    company_view,
    number_values,
    scheme_outline,
)
from tksim.algorithm import DEFAULT_ALGORITHM, default_document, parse_algorithm, scheme_numbers
from tksim.scenario import CarrierTuning, Scenario, with_company_algorithm, with_company_tuning
from tksim.web.app import create_app
from tksim.web.session import LiveSession
from tksim.world.clock import MSK

CLOSE = datetime(2026, 11, 2, 18, 0, tzinfo=MSK)


def _node(document: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(node for node in document["nodes"] if node["id"] == node_id)


def test_agent_numbers_are_the_numbers_of_the_scheme(scenario: Scenario) -> None:
    company = scenario.find_company("ТК1")
    numbers = company_numbers(company)
    assert [number.key for number in numbers] == SCHEME_KEYS
    values = number_values(company)
    # Параметры ТК — из схемы; пустые числа блоков — из настроек компании.
    assert values["out_direction_margin"] == DEFAULT_ALGORITHM.params.out_direction_margin == 12
    assert values["instant__extra"] == 5
    assert (values["wait__min"], values["wait__max"], values["stall__limit"]) == (
        company.policy.carrier_offer_window_min,
        company.policy.carrier_offer_window_max,
        company.policy.carrier_stall_max_min,
    )
    by_key = {number.key: number for number in numbers}
    assert by_key["wait__max"].integer and by_key["wait__max"].bounds() == "целое число не меньше 0"
    assert by_key["idle_step_hours"].bounds() == "число больше 0"
    assert by_key["home_direction_margin"].bounds() == ""


def test_adding_a_block_gives_the_agent_one_more_number(scenario: Scenario) -> None:
    """Вторая проверка запаса в цепочке после окна: её число сразу входит в набор агента."""
    document = default_document()
    document["nodes"].append({"id": "late", "type": "covers_margin", "x": 40, "y": 920, "params": {"extra": 1}})
    document["nodes"].append({"id": "spare", "type": "covers_margin", "x": 900, "y": 900, "params": {"extra": 7}})
    for edge in document["edges"]:
        if (edge["from"], edge["port"]) == ("passes", "yes"):
            edge["to"] = "late"
    document["edges"] += [
        {"from": "late", "port": "yes", "to": "ready_late"},
        {"from": "late", "port": "no", "to": "passes_no"},
    ]
    _node(document, "late")["title"] = "Хватает после окна?"
    tuned = with_company_algorithm(scenario, "ТК1", parse_algorithm(document))
    company = tuned.find_company("ТК1")
    keys = [number.key for number in company_numbers(company)]
    assert keys == [*SCHEME_KEYS, "late__extra"]
    # Блок без входящей связи в решении не участвует — и агенту его число не даётся.
    assert "spare__extra" not in keys
    label = next(number.label for number in company_numbers(company) if number.key == "late__extra")
    assert label == "«Хватает после окна?»: запас к марже"
    outline = scheme_outline(company)
    assert "«Хватает после окна?» (блок «Покрывает маржу + запас?») (число late__extra)" in outline
    assert "ждать окно от wait__min до wait__max минут" in outline
    assert "пауза не дольше stall__limit минут" in outline
    assert scenario.find_company("ТК2").flow == LOGIC_ALGORITHM


def test_prompt_lists_every_number_and_the_scheme(scenario: Scenario, tmp_path: Path) -> None:
    script = Script([])
    engine, sim = _world(scenario, tmp_path, script)
    try:
        prompt = build_prompt(sim, engine.clock.now)
        head = prompt.split("Данные ТК1:\n", 1)[0]
        assert "Верни JSON ровно с этими числами (28) и строкой reasoning" in head
        assert "- position_value_share_pct — учёт ценности города выгрузки, %." in head
        assert "position_value_share_pct процентов разницы «ценность города выгрузки − ценность города, " in head
        for key in SCHEME_KEYS:
            assert f"- {key} — " in head, key
        assert "- wait__max — «Ожидание»: окно до, мин. Целое число не меньше 0. Сейчас 20." in head
        assert "- idle_step_hours — шаг простоя, ч." in head and "Число больше 0. Сейчас 3." in head
        assert "- margin_min не больше margin_max." in head
        assert "- wait__min не больше wait__max." in head
        assert "Блоки схемы и связи между ними ты тоже не меняешь — только числа." in head
        assert "Вход «Экспедитор назвал ставку»:" in head
        assert "- «Покрывает маржу + запас?» (число instant__extra): да → ответ «Готов»;" in head
        assert "Вход «Экспедитор предложил сделку»:" in head
        assert "Вход «Экспедитор запросил ставку»:" in head
        assert "ждать окно от wait__min до wait__max минут: далее → «Проходит порог или круг?»" in head
        assert "пауза не дольше stall__limit минут: далее → «Проходит порог или круг?»" in head
        assert "пять" not in head
        view = company_view(sim, engine.clock.now)
        assert list(view["parameters"]) == SCHEME_KEYS
        assert view["parameters"]["stall__limit"] == 40
    finally:
        engine.close()


def test_agent_changes_block_numbers_and_formula_constants(scenario: Scenario, tmp_path: Path) -> None:
    script = Script(
        [
            _json(
                instant__extra=2,
                wait__max=30,
                stall__limit=15,
                out_direction_margin=14,
                idle_step_hours=2,
                reasoning="Отвечаю быстрее и жду дольше.",
            )
        ]
    )
    engine, sim = _world(scenario, tmp_path, script)
    cargo = _cargo(engine.clock.now)
    sim.add_cargo(cargo)
    truck = sim._company_trucks("ТК1")[0]
    try:
        assert sim.carrier._truck_margin("ТК1", cargo, truck) == 12
        sim.run_until(MORNING)
        company = sim._company("ТК1")
        flow = company.flow
        instant, wait, stall = flow.node("instant"), flow.node("wait"), flow.node("stall")
        assert instant is not None and instant.param("extra") == 2
        # «От» агент не трогал: блок и дальше берёт его из настроек компании.
        assert wait is not None and wait.param("min") is None and wait.param("max") == 30
        assert stall is not None and stall.param("limit") == 15
        assert flow.params.out_direction_margin == 14 and flow.params.idle_step_hours == 2
        # Пять чисел порога в прогоне — те же, что в схеме.
        assert company.tuning == CarrierTuning(**flow.params.tuning())
        assert company.tuning.home_direction_margin == 6 and flow.params.concession_step == 1.5
        # Блоки и связи агент не меняет.
        assert flow.edges == DEFAULT_ALGORITHM.edges
        assert [node.type for node in flow.nodes] == [node.type for node in DEFAULT_ALGORITHM.nodes]
        assert sim._company("ТК2").flow == LOGIC_ALGORITHM

        row = sim.parameter_journal[0]
        assert not row.unchanged
        assert row.before["wait__max"] == 20 and row.after["wait__max"] == 30
        title = row.title()
        assert "«Ожидание»: окно до, мин 20 → 30" in title
        assert "«Покрывает маржу + запас?»: запас к марже 5 → 2" in title
        assert "маржа выезда из дома 12 → 14" in title
        # В заголовке только изменившиеся числа.
        assert "маржа плеча мимо дома" not in title and "окно от" not in title
        assert number_values(company) == row.after
    finally:
        engine.close()


def test_number_outside_bounds_changes_nothing(scenario: Scenario, tmp_path: Path) -> None:
    script = Script([_json(wait__min=45), _json(reasoning="Теперь в границах.")])
    engine, sim = _world(scenario, tmp_path, script)
    try:
        sim.run_until(SECOND)
        first, second = sim.parameter_journal
        assert first.unchanged and first.reason.startswith("неверное значение: ")
        assert "«от» больше «до»" in first.reason and first.before == first.after
        assert "без изменений" in first.title()
        assert not second.unchanged
        assert sim._company("ТК1").tuning.home_direction_margin == 6
        assert second.title().endswith("шаг уступки 0 → 1,5; порог пары «в круг», % 5 → 8")
    finally:
        engine.close()


def test_answer_with_the_same_numbers_keeps_the_scheme(scenario: Scenario, tmp_path: Path) -> None:
    same = {number.key: number.value for number in company_numbers(scenario.find_company("ТК1"))}
    script = Script([json.dumps({**same, "reasoning": "День ровный, числа оставляю."})])
    engine, sim = _world(scenario, tmp_path, script)
    saved: list[str] = []
    sim.scheme_applied = lambda company_id, algorithm: saved.append(company_id)
    try:
        sim.run_until(MORNING)
        row = sim.parameter_journal[0]
        assert not row.unchanged and row.before == row.after
        assert row.title() == "Параметры ТК1 на 02.11.2026: числа прежние"
        assert sim._company("ТК1").flow == LOGIC_ALGORITHM
        assert saved == ["ТК1"]
    finally:
        engine.close()


def test_agent_follows_a_scheme_edited_during_the_run(scenario: Scenario, tmp_path: Path) -> None:
    """Схему поправили в редакторе: в тот же вечер агент получает её числа и отвечает уже ими."""
    document = default_document()
    document["nodes"] = [node for node in document["nodes"] if node["id"] != "stall"]
    document["edges"] = [
        edge for edge in document["edges"] if edge["from"] != "stall" and edge["to"] != "stall"
    ]
    document["edges"].append({"from": "recheck", "port": "yes", "to": "confirm"})
    document["params"]["pass_direction_margin"] = 9
    keys = [key for key in SCHEME_KEYS if key != "stall__limit"]
    answer = json.loads(_json(pass_direction_margin=8))
    del answer["stall__limit"]
    script = Script([_json(), json.dumps(answer)])
    engine, sim = _world(scenario, tmp_path, script)
    try:
        engine.scenario = with_company_algorithm(engine.scenario, "ТК1", parse_algorithm(document))
        sim.generator.scenario = engine.scenario
        assert list(number_values(sim._company("ТК1"))) == keys
        sim.run_until(SECOND)
        first, second = sim.parameter_journal
        # Первый ответ — под встроенную схему: в нём лишнее число, которого в схеме уже нет.
        assert first.unchanged and first.reason == "неверная форма ответа"
        assert "stall__limit" not in script.prompts[0].split("Данные ТК1:\n", 1)[0]
        assert not second.unchanged and list(second.after) == keys
        assert sim._company("ТК1").flow.params.pass_direction_margin == 8
        assert sim._company("ТК1").flow.node("stall") is None
    finally:
        engine.close()


def test_direct_tuning_change_reaches_the_scheme(scenario: Scenario) -> None:
    tuned = with_company_tuning(scenario, "ТК1", CarrierTuning(home_direction_margin=9, concession_step=2))
    company = tuned.find_company("ТК1")
    assert company.flow.params.home_direction_margin == 9 and company.flow.params.concession_step == 2
    assert number_values(company)["home_direction_margin"] == 9
    back = with_company_tuning(tuned, "ТК1", CarrierTuning())
    assert back.find_company("ТК1").flow == LOGIC_ALGORITHM


# --- Страница: числа агента живут в сохранённой схеме ТК ---


def _session(tmp_path: Path, script: Script, name: str = "live.sqlite") -> LiveSession:
    session = LiveSession(tmp_path / name, seed=4, algorithm_path=tmp_path / "algorithms.json")
    assert session.sim.daily_agent is not None
    session.set_model(True)
    session.sim.daily_agent = DailyParameterAgent(script)
    script.sim = session.sim
    return session


def test_agent_numbers_are_written_into_the_saved_scheme(tmp_path: Path) -> None:
    script = Script([_json(instant__extra=3, wait__max=25, margin_max=28)])
    session = _session(tmp_path, script)
    try:
        before = session.algorithm("ТК1")
        assert before["own"] is False and before["daily_agent"] is True
        assert not (tmp_path / "algorithms.json").exists()
        session.sim.run_until(MORNING)

        shown = session.algorithm("ТК1")
        # Редактор показывает числа агента: это свой вариант ТК1, отметка версии сменилась.
        assert shown["own"] is True and shown["revision"] != before["revision"]
        assert _node(shown["algorithm"], "instant")["params"]["extra"] == 3
        assert _node(shown["algorithm"], "wait")["params"] == {"mode": "window", "min": None, "max": 25, "limit": None}
        assert shown["algorithm"]["params"]["margin_max"] == 28
        assert shown["algorithm"]["params"]["home_direction_margin"] == 6
        stored = json.loads((tmp_path / "algorithms.json").read_text(encoding="utf-8"))
        assert list(stored["companies"]) == ["ТК1"] and stored["default"] is None
        assert stored["companies"]["ТК1"] == shown["algorithm"]
        # Остальные ТК идут по варианту по умолчанию, его агент не трогает.
        assert session.algorithm("ТК2")["own"] is False
        assert session.algorithm("ТК2")["algorithm"] == DEFAULT_ALGORITHM.to_dict()

        # Сброс прогона стартует с чисел агента.
        session.reset()
        company = session.engine.scenario.find_company("ТК1")
        assert company.flow.params.margin_max == 28 and company.tuning.home_direction_margin == 6
        instant = company.flow.node("instant")
        assert instant is not None and instant.param("extra") == 3
    finally:
        session.close()

    again = LiveSession(tmp_path / "again.sqlite", seed=4, algorithm_path=tmp_path / "algorithms.json")
    try:
        assert again.engine.scenario.find_company("ТК1").flow.params.margin_max == 28
        assert again.engine.scenario.find_company("ТК2").flow is DEFAULT_ALGORITHM
    finally:
        again.close()


def test_refused_or_unchanged_answer_does_not_touch_the_saved_scheme(tmp_path: Path) -> None:
    same = {number.key: number.value for number in scheme_numbers(DEFAULT_ALGORITHM, DEFAULT_INHERITED)}
    script = Script(["не json", json.dumps({**same, "reasoning": "Числа оставляю."})])
    session = _session(tmp_path, script)
    try:
        session.sim.run_until(SECOND)
        refused, kept = session.sim.parameter_journal
        assert refused.unchanged and not kept.unchanged and kept.before == kept.after
        # ТК1 по-прежнему идёт по варианту по умолчанию: своего варианта агент не завёл.
        assert session.algorithm("ТК1")["own"] is False
        assert not (tmp_path / "algorithms.json").exists()
    finally:
        session.close()


def test_editor_opened_before_the_agent_is_told_about_the_newer_numbers(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "web.sqlite",
        seed=4,
        autostart=False,
        settings_path=tmp_path / "system.json",
        company_settings_path=tmp_path / "companies.json",
        algorithm_path=tmp_path / "algorithms.json",
    )
    session = app.state.session
    session.set_model(True)
    script = Script([_json(instant__extra=3)])
    session.sim.daily_agent = DailyParameterAgent(script)
    script.sim = session.sim
    with TestClient(app) as client:
        opened = client.get("/api/companies/ТК1/algorithm").json()
        session.sim.run_until(MORNING)
        edited = opened["algorithm"]
        _node(edited, "stall")["params"]["limit"] = 10
        refused = client.post("/api/companies/ТК1/algorithm", params={"base": opened["revision"]}, json=edited)
        assert refused.status_code == 409
        company = session.engine.scenario.find_company("ТК1")
        instant = company.flow.node("instant")
        assert instant is not None and instant.param("extra") == 3
        # Редактор перечитал схему: числа агента в ней, правка паузы ложится поверх.
        fresh = client.get("/api/companies/ТК1/algorithm").json()
        assert _node(fresh["algorithm"], "instant")["params"]["extra"] == 3
        _node(fresh["algorithm"], "stall")["params"]["limit"] = 10
        saved = client.post("/api/companies/ТК1/algorithm", params={"base": fresh["revision"]}, json=fresh["algorithm"])
        assert saved.status_code == 200
        company = session.engine.scenario.find_company("ТК1")
        assert number_values(company)["stall__limit"] == 10 and number_values(company)["instant__extra"] == 3
