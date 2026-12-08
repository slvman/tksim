"""Алгоритм экспедитора: схема из блоков, её проверка, решения агента по схеме и страница редактора."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from test_ask_price import _human
from test_carrier_algorithm import _relink
from test_phase1_sim import _cargo
from test_round_ask_rate import _answer_texts, _back, _carrier_asks, _price_asked
from tksim import algorithm as carrier_scheme
from tksim.agents.rules import CARRIER_ASK_OVER_PCT, offer_rate
from tksim.algorithm import AlgorithmError
from tksim.forwarder_algorithm import (
    ASK_OVER_PCT,
    BLOCK_LIST,
    BLOCKS,
    DEFAULT_ALGORITHM,
    INHERITED,
    REQUIRED_ENTRY,
    VERSION,
    ForwarderAlgorithm,
    catalog,
    default_document,
    parse_algorithm,
    upgrade_document,
    upgrade_notes,
)
from tksim.rates.provider import GapRateProvider
from tksim.scenario import Policy, with_forwarder_algorithm
from tksim.sim.runner import WorldSim
from tksim.sim.types import Negotiation, Offer
from tksim.web.app import create_app
from tksim.web.settings import SettingsError
from tksim.world.engine import WorldEngine


def _node(document: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(node for node in document["nodes"] if node["id"] == node_id)


def _drop(document: dict[str, Any], *prefixes: str) -> None:
    """Убрать из схемы цепочку: все блоки, чей id начинается с одного из префиксов."""
    gone = {node["id"] for node in document["nodes"] if node["id"].startswith(prefixes)}
    document["nodes"] = [node for node in document["nodes"] if node["id"] not in gone]
    document["edges"] = [
        edge for edge in document["edges"] if edge["from"] not in gone and edge["to"] not in gone
    ]


def _use(engine: WorldEngine, document: dict[str, Any], forwarder_id: str = "Эксп1") -> ForwarderAlgorithm:
    algorithm = parse_algorithm(document)
    engine.scenario = with_forwarder_algorithm(engine.scenario, forwarder_id, algorithm)
    return algorithm


def _sim(engine: WorldEngine) -> WorldSim:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    return sim


def _types(sim: WorldSim) -> list[str]:
    return [item.envelope["type"] for item in sim.bus.messages.values() if item.envelope]


# --- Модель ---


def test_builtin_scheme_is_valid_and_uses_every_block() -> None:
    assert parse_algorithm(DEFAULT_ALGORITHM.to_dict()) == DEFAULT_ALGORITHM
    assert DEFAULT_ALGORITHM.to_dict()["version"] == VERSION
    assert {node.type for node in DEFAULT_ALGORITHM.nodes} == set(BLOCKS)
    places = [(node.x, node.y) for node in DEFAULT_ALGORITHM.nodes]
    assert len(places) == len(set(places))
    # Пустое число блока — «как в настройках компании»: встроенная схема своих чисел не задаёт.
    for node in DEFAULT_ALGORITHM.nodes:
        for spec in node.block.params:
            assert node.param(spec.key) == spec.default
            assert spec.inherit is None or spec.default is None


def test_blocks_do_not_collide_with_the_carrier_scheme() -> None:
    assert not set(BLOCKS) & set(carrier_scheme.BLOCKS)
    assert ASK_OVER_PCT == CARRIER_ASK_OVER_PCT
    inherited = {spec.inherit for block in BLOCK_LIST for spec in block.params if spec.inherit}
    assert inherited == set(INHERITED)
    assert inherited <= set(Policy.__dataclass_fields__)
    listed = catalog()
    assert [item["key"] for item in listed["params"]] == [
        "reply_reserve_min",
        "low_rate_carriers",
        "first_ask_limit",
        "ready_order",
    ]
    assert listed["required_entry"] == REQUIRED_ENTRY
    assert {block["group"] for block in listed["blocks"]} == set(listed["groups"])


def test_scheme_check_names_the_problem() -> None:
    document = default_document()
    document["nodes"].append({"id": "alien", "type": "start", "x": 0, "y": 0})
    with pytest.raises(AlgorithmError, match="Неизвестный тип блока: start"):
        parse_algorithm(document)
    with pytest.raises(AlgorithmError, match="Неизвестный тип блока: fw_cargo"):
        carrier_scheme.parse_algorithm({**carrier_scheme.default_document(), "nodes": default_document()["nodes"]})

    document = default_document()
    _drop(document, "step", "deal", "collect", "next", "counter", "queue", "pause")
    with pytest.raises(AlgorithmError, match="нет входа «Шаг переговоров по грузу»"):
        parse_algorithm(document)

    document = default_document()
    document["edges"] = [edge for edge in document["edges"] if (edge["from"], edge["port"]) != ("step_low", "no")]
    with pytest.raises(AlgorithmError, match="«Отказ «низкая ставка» и маржа выше пола\\?» не подключён выход «нет»"):
        parse_algorithm(document)

    # Блок раунда в шаге переговоров стоять не может.
    document = default_document()
    _relink(document, "step_low", "no", "round_ask")
    with pytest.raises(AlgorithmError, match="стоит в шаге переговоров, а работает только в цепочке раунда"):
        parse_algorithm(document)

    document = default_document()
    _relink(document, "step_drop", "next", "step_live")
    with pytest.raises(AlgorithmError, match="Блоки замкнуты в кольцо"):
        parse_algorithm(document)

    document = default_document()
    document["nodes"].append({"id": "second", "type": "fw_asked", "x": 0, "y": 0})
    with pytest.raises(AlgorithmError, match="Вход «ТК спросила «груз ещё в силе\\?»» должен быть один"):
        parse_algorithm(document)

    with pytest.raises(AlgorithmError, match="неизвестное поле «margin_min»"):
        parse_algorithm({**default_document(), "params": {"margin_min": 1}})

    document = default_document()
    _node(document, "step_cut")["params"] = {"after": 1.5}
    with pytest.raises(AlgorithmError, match="«Снизить маржу через» — нужно целое число"):
        parse_algorithm(document)


def test_only_the_step_entry_is_required() -> None:
    document = default_document()
    _drop(document, "cargo", "round", "confirm", "asked")
    scheme = parse_algorithm(document)
    assert [node.type for node in scheme.nodes if node.block.opens] == ["fw_step"]


# --- Решения агента по схеме ---


def test_numbers_of_the_blocks_replace_company_settings(engine: WorldEngine) -> None:
    """Число блока действует вместо настройки компании; пустое — берёт её."""
    cargo = _cargo(engine.clock.now, price_rub=20_000)
    plain = _sim(engine)
    plain.add_cargo(cargo)
    usual = Negotiation("Эксп1", 20, price_asked=True)
    assert plain.forwarder._advance_negotiation("Эксп1", cargo, usual) is False
    policy = engine.scenario.find_company("Эксп1").policy
    now = engine.clock.now

    document = default_document()
    _node(document, "step_later")["params"] = {"hours": 5}
    _node(document, "step_cut")["params"] = {"after": 7}
    _node(document, "pause_reduce")["params"] = {"step": 2.5}
    _use(engine, document)
    sim = _sim(engine)
    sim.add_cargo(cargo)

    # Раунд без отказов: новый раунд — через часы блока, не компании.
    idle = Negotiation("Эксп1", 20, price_asked=True, offered={"ТК1": "gone"})
    sim.offers["gone"] = _declined(sim, cargo, "gone", "no_truck")
    assert sim.forwarder._advance_negotiation("Эксп1", cargo, idle) is True
    assert idle.next_round_at == sim._later(now, 5 * 3600) != sim._later(now, policy.next_round_hours * 3600)
    assert not idle.pending_cut

    # Отказ «низкая ставка»: снижение маржи — через минуты блока и на шаг блока.
    low = Negotiation("Эксп1", 20, price_asked=True, offered={"ТК1": "low"})
    sim.offers["low"] = _declined(sim, cargo, "low", "low_rate")
    assert sim.forwarder._advance_negotiation("Эксп1", cargo, low) is True
    assert low.pending_cut and low.next_round_at == sim._later(now, 7 * 60)
    engine.clock.jump_to(now + timedelta(minutes=8))
    assert sim.forwarder._advance_negotiation("Эксп1", cargo, low) is True
    assert low.margin_pct == 17.5 and not low.pending_cut
    assert _types(sim)[-1] == "offer"


def _declined(sim: WorldSim, cargo: Any, offer_id: str, reason: str) -> Any:
    from tksim.sim.types import Offer

    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo.cargo_id, title=offer_id)
    return Offer(
        offer_id,
        cargo.cargo_id,
        "Эксп1",
        "ТК1",
        1,
        8_000,
        "declined",
        reason=reason,
        conversation_id=dialog.conversation_id,
    )


def test_start_margin_block_sets_the_opening_margin(engine: WorldEngine) -> None:
    document = default_document()
    _node(document, "cargo_margin")["params"] = {"desired": 33, "lift": 0}
    _use(engine, document)
    sim = _sim(engine)
    sim.add_cargo(_cargo(engine.clock.now, price_rub=20_000))
    sim._forwarders()
    assert sim.negotiations["C-EXT"].margin_pct == 33
    assert _types(sim) == ["ask_price"]

    # Экспедитор без своей схемы идёт по настройкам компании.
    other = _sim(engine)
    engine.scenario = with_forwarder_algorithm(engine.scenario, "Эксп1", None)
    other.add_cargo(_cargo(engine.clock.now, price_rub=20_000))
    other._forwarders()
    assert other.negotiations["C-EXT"].margin_pct != 33


def test_scheme_without_the_price_request_names_the_rate_at_once(engine: WorldEngine) -> None:
    """Правка связей меняет порядок: «Ставки уже запрашивали?» → оба выхода в опрос со ставкой."""
    document = default_document()
    _relink(document, "round_asked", "no", "round_poll")
    _use(engine, document)
    sim = _sim(engine)
    sim.add_cargo(_cargo(engine.clock.now, price_rub=20_000))
    sim._forwarders()
    assert _types(sim) == ["offer"]
    margin = sim.negotiations["C-EXT"].margin_pct
    sent = next(item.envelope for item in sim.bus.messages.values() if item.envelope)
    assert sent["rate_rub"] == offer_rate(20_000, margin)


def test_missing_entries_fall_back_to_the_builtin_chain(engine: WorldEngine) -> None:
    """В схеме только шаг переговоров: новый груз, раунд и вопрос ТК идут по встроенным цепочкам."""
    document = default_document()
    _drop(document, "cargo", "round", "confirm", "asked")
    _use(engine, document)
    sim, ask = _price_asked(engine, _back(engine.clock.now, 15_000.0))
    sim._forwarders()
    answer = _carrier_asks(sim, ask)
    assert answer["valid"] is True and answer["rate_rub"] == offer_rate(15_000, sim.negotiations["C-BACK"].margin_pct)


def test_reply_blocks_decide_the_answer_to_the_carrier(engine: WorldEngine) -> None:
    """«Груз ещё предлагается?» → «да» сразу в «уже не предлагаю»: экспедитор так и отвечает."""
    document = default_document()
    _relink(document, "asked_offered", "yes", "asked_gone")
    _use(engine, document)
    sim, ask = _price_asked(engine, _back(engine.clock.now, 15_000.0))
    sim._forwarders()
    answer = _carrier_asks(sim, ask)
    assert answer["valid"] is False and "rate_rub" not in answer
    assert _answer_texts(sim) == ["Нет, груз C-BACK уже не предлагаю."]


def test_valid_reply_never_offers_a_taken_cargo(engine: WorldEngine) -> None:
    """Схема отвечает «в силе» без проверки груза — блок ответа сам не предлагает то, чего уже нет."""
    document = default_document()
    _relink(document, "asked_offered", "no", "asked_valid")
    _use(engine, document)
    sim, ask = _price_asked(engine, _back(engine.clock.now, 15_000.0))
    sim._forwarders()
    sim.cargos["C-BACK"].state = "expired"
    answer = _carrier_asks(sim, ask)
    assert answer["valid"] is False
    assert [_human(text) for text in _answer_texts(sim)] == ["Нет, груз C-BACK уже не предлагаю."]


# --- Страница и файл вариантов ---


def _app(tmp_path: Path, db: str = "web.sqlite"):
    return create_app(
        db_path=tmp_path / db,
        seed=4,
        autostart=False,
        settings_path=tmp_path / "system.json",
        company_settings_path=tmp_path / "companies.json",
        algorithm_path=tmp_path / "algorithms.json",
    )


def _company(app, company_id: str):
    return app.state.session.engine.scenario.find_company(company_id)


def test_page_opens_for_forwarders(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        first = client.get("/algorithm/forwarder", follow_redirects=False)
        assert first.status_code == 307
        assert first.headers["location"] == "/company/%D0%AD%D0%BA%D1%81%D0%BF1/algorithm"
        page = client.get("/company/Эксп1/algorithm")
        assert page.status_code == 200 and "/static/algorithm.js" in page.text
        assert client.get("/company/нет-такой/algorithm").status_code == 404
        for path in ("/", "/margin", "/model", "/settings", "/settings/companies", "/company/Эксп1"):
            text = client.get(path).text
            assert 'href="/algorithm/forwarder">Алгоритм Эксп</a>' in text, path
            assert 'href="/algorithm"' in text, path

        data = client.get("/api/companies/Эксп2/algorithm").json()
        assert data["id"] == "Эксп2" and data["side"] == "forwarder"
        assert data["own"] is False and data["default_saved"] is False and data["daily_agent"] is False
        assert data["algorithm"] == data["default"] == data["builtin"] == DEFAULT_ALGORITHM.to_dict()
        assert [item["id"] for item in data["peers"]] == ["Эксп1", "Эксп2", "Эксп3"]
        policy = _company(app, "Эксп2").policy
        assert data["policy"] == {key: getattr(policy, key) for key in INHERITED}
        assert len(data["revision"]) == 16
        assert data["catalog"]["groups"]["action"] == {"one": "действие", "many": "Действия"}
        assert data["catalog"]["stages"]["step"] == "в шаге переговоров"
        # Схема ТК осталась своей: у неё свои блоки и своя сторона.
        carrier = client.get("/api/companies/ТК1/algorithm").json()
        assert carrier["side"] == "carrier" and carrier["peers"] == carrier["carriers"]
        assert not {item["key"] for item in carrier["catalog"]["blocks"]} & set(BLOCKS)
    assert _company(app, "Эксп2").forwarder_flow is DEFAULT_ALGORITHM
    assert not (tmp_path / "forwarder_algorithms.json").exists()


def test_own_variant_changes_one_forwarder_and_survives_restart(tmp_path: Path) -> None:
    app = _app(tmp_path)
    document = default_document()
    _node(document, "step_later")["params"] = {"hours": 6}
    with TestClient(app) as client:
        saved = client.post("/api/companies/Эксп2/algorithm", json=document)
        assert saved.status_code == 200
        body = saved.json()
        assert body["own"] is True and [item["own"] for item in body["peers"]] == [False, True, False]
        assert _node(body["algorithm"], "step_later")["params"]["hours"] == 6
        later = _company(app, "Эксп2").forwarder_flow.node("step_later")
        assert later is not None and later.param("hours") == 6
        assert _company(app, "Эксп1").forwarder_flow is DEFAULT_ALGORITHM
        assert app.state.session.sim.generator.scenario is app.state.session.engine.scenario
        # Схема ТК в запрос экспедитора не проходит, а его схема — в запрос ТК.
        assert client.post("/api/companies/Эксп1/algorithm", json=carrier_scheme.default_document()).status_code == 422
        assert client.post("/api/companies/ТК1/algorithm", json=document).status_code == 422
    stored = json.loads((tmp_path / "forwarder_algorithms.json").read_text(encoding="utf-8"))
    assert stored["default"] is None and list(stored["companies"]) == ["Эксп2"]
    # Файл схем ТК при этом не появился.
    assert not (tmp_path / "algorithms.json").exists()

    again = _app(tmp_path, "fresh.sqlite")
    with TestClient(again) as client:
        body = client.get("/api/companies/Эксп2/algorithm").json()
        assert body["own"] is True and _node(body["algorithm"], "step_later")["params"]["hours"] == 6
        # Сброс прогона читает тот же файл.
        assert client.post("/api/sim/reset").status_code == 200
        later = _company(again, "Эксп2").forwarder_flow.node("step_later")
        assert later is not None and later.param("hours") == 6
        assert _company(again, "Эксп1").forwarder_flow is DEFAULT_ALGORITHM


def test_default_variant_reaches_every_forwarder_without_its_own(tmp_path: Path) -> None:
    app = _app(tmp_path)
    own = default_document()
    _node(own, "step_later")["params"] = {"hours": 1}
    shared = default_document()
    _node(shared, "step_later")["params"] = {"hours": 8}

    def hours(company_id: str) -> Any:
        node = _company(app, company_id).forwarder_flow.node("step_later")
        assert node is not None
        return node.param("hours")

    with TestClient(app) as client:
        assert client.post("/api/companies/Эксп1/algorithm", json=own).status_code == 200
        assert client.post("/api/companies/Эксп2/algorithm", json=own).status_code == 200
        saved = client.post("/api/algorithm/default", params={"company": "Эксп2"}, json=shared)
        assert saved.status_code == 200
        body = saved.json()
        assert body["id"] == "Эксп2" and body["own"] is False and body["default_saved"] is True
        assert body["applied_to"] == ["Эксп2", "Эксп3"] and body["kept_own"] == ["Эксп1"]
        assert [hours(item) for item in ("Эксп1", "Эксп2", "Эксп3")] == [1, 8, 8]
        # Вариант по умолчанию у ТК свой: схема экспедиторов его не трогает.
        assert client.get("/api/companies/ТК1/algorithm").json()["default_saved"] is False

        followed = client.delete("/api/companies/Эксп1/algorithm")
        assert followed.status_code == 200 and followed.json()["own"] is False
        assert hours("Эксп1") == 8
    stored = json.loads((tmp_path / "forwarder_algorithms.json").read_text(encoding="utf-8"))
    assert stored["companies"] == {} and _node(stored["default"], "step_later")["params"]["hours"] == 8


def test_stale_editor_and_broken_scheme_are_refused(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        opened = client.get("/api/companies/Эксп1/algorithm").json()
        newer = default_document()
        _node(newer, "step_later")["params"] = {"hours": 9}
        assert client.post("/api/companies/Эксп1/algorithm", json=newer).status_code == 200
        mine = default_document()
        refused = client.post("/api/companies/Эксп1/algorithm", params={"base": opened["revision"]}, json=mine)
        assert refused.status_code == 409 and "Схему успели изменить" in refused.json()["detail"]

        broken = default_document()
        broken["edges"] = [edge for edge in broken["edges"] if (edge["from"], edge["port"]) != ("step_low", "no")]
        answer = client.post("/api/companies/Эксп1/algorithm", json=broken)
        assert answer.status_code == 422 and "не подключён выход «нет»" in answer.json()["detail"]
        later = _company(app, "Эксп1").forwarder_flow.node("step_later")
        assert later is not None and later.param("hours") == 9


def test_corrupt_forwarder_file_is_reported(tmp_path: Path) -> None:
    (tmp_path / "forwarder_algorithms.json").write_text('{"companies": {"Эксп1": {"nodes": []}}}', encoding="utf-8")
    with pytest.raises(SettingsError, match="Файл алгоритмов экспедиторов повреждён"):
        _app(tmp_path)
    (tmp_path / "forwarder_algorithms.json").write_text(
        json.dumps({"companies": {"ТК1": default_document()}}), encoding="utf-8"
    )
    with pytest.raises(SettingsError, match="есть только у экспедитора"):
        _app(tmp_path)


def test_old_forwarder_file_gets_the_builtin_knobs() -> None:
    """Файл версии 2 этих чисел не знал: при чтении они встают как прежний ход."""
    old = default_document()
    old["version"] = 2
    old["params"] = {}
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    assert upgraded["params"]["reply_reserve_min"] == 0
    assert upgraded["params"]["low_rate_carriers"] == 1
    assert upgraded["params"]["first_ask_limit"] == 0
    assert upgraded["params"]["ready_order"] == "eta"
    assert parse_algorithm(upgraded) == DEFAULT_ALGORITHM
    assert upgrade_document(upgraded) is upgraded
    notes = upgrade_notes(old)
    assert len(notes) == 1 and "прежнее поведение" in notes[0]
    own = dict(old, params={"reply_reserve_min": 40, "low_rate_carriers": 2})
    migrated = upgrade_document(own)
    assert migrated["params"]["reply_reserve_min"] == 40
    assert migrated["params"]["low_rate_carriers"] == 2
    assert migrated["params"]["first_ask_limit"] == 0
    own_notes = upgrade_notes(own)
    assert len(own_notes) == 1 and "первом опросе" in own_notes[0]
    assert "Запас до конца дня" not in own_notes[0]


def test_reserve_stops_only_this_forwarders_new_dialogs(engine: WorldEngine) -> None:
    document = default_document()
    document["params"]["reply_reserve_min"] = 40
    _use(engine, document)
    sim = _sim(engine)
    morning = engine.clock.now
    assert sim.forwarder._may_open("Эксп1") and sim.forwarder._may_open("Эксп2")
    engine.advance_to(morning.replace(hour=17, minute=30))
    # До конца дня 30 минут: системная тишина ещё не наступила, запас Эксп1 уже закрыл новые диалоги.
    assert not sim.forwarder._may_open("Эксп1")
    assert sim.forwarder._may_open("Эксп2")
    cargo = _cargo(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    sim._forwarders()
    assert _types(sim) == []
    assert sim.negotiations["C-EXT"].next_round_at == sim._next_morning(engine.clock.now)


def test_reserve_still_answers_in_an_open_dialog(engine: WorldEngine) -> None:
    """В 17:30 системная тишина ещё не наступила: ответ в открытом диалоге уходит, новый диалог нет."""
    document = default_document()
    document["params"]["reply_reserve_min"] = 40
    _use(engine, document)
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo.cargo_id, title="ETK")
    assert dialog is not None
    sim.offers["q"] = Offer(
        "q",
        cargo.cargo_id,
        "Эксп1",
        "ТК1",
        1,
        0,
        "quoted",
        counter_rate_rub=15_000,
        conversation_id=dialog.conversation_id,
        ask_price=True,
    )
    negotiation = Negotiation("Эксп1", 20, price_asked=True, offered={"ТК1": "q"}, round=1)
    engine.advance_to(engine.clock.start.replace(hour=17, minute=30))
    assert sim._dialogs_allowed() and not sim.forwarder._may_open("Эксп1")
    assert sim.forwarder._send_counters("Эксп1", cargo, negotiation) is True
    assert negotiation.countered == {"ТК1"}
    negotiation.queue = ["ТК2"]
    negotiation.pending_rates["ТК2"] = 16_000
    assert sim.forwarder._outreach_next("Эксп1", cargo, negotiation) is False
    assert negotiation.queue == ["ТК2"]


def test_reserve_skips_a_closed_head_and_answers_the_open_dialog(engine: WorldEngine) -> None:
    """Закрытый диалог в голове очереди не откатывает ответ ТК, чей диалог ещё открыт."""
    document = default_document()
    document["params"]["reply_reserve_min"] = 40
    _use(engine, document)
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    closed = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК2", cargo_id=cargo.cargo_id, title="ETK")
    opened = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo.cargo_id, title="ETK")
    assert closed is not None and opened is not None
    sim.bus.close(closed.conversation_id)
    sim.offers["closed"] = Offer(
        "closed",
        cargo.cargo_id,
        "Эксп1",
        "ТК2",
        1,
        0,
        "quoted",
        counter_rate_rub=15_000,
        conversation_id=closed.conversation_id,
        ask_price=True,
    )
    sim.offers["open"] = Offer(
        "open",
        cargo.cargo_id,
        "Эксп1",
        "ТК1",
        1,
        0,
        "quoted",
        counter_rate_rub=15_000,
        conversation_id=opened.conversation_id,
        ask_price=True,
    )
    negotiation = Negotiation(
        "Эксп1", 20, price_asked=True, offered={"ТК2": "closed", "ТК1": "open"}, round=1
    )
    engine.advance_to(engine.clock.start.replace(hour=17, minute=30))
    assert sim._dialogs_allowed() and not sim.forwarder._may_open("Эксп1")
    assert sim.forwarder._send_counters("Эксп1", cargo, negotiation) is True
    assert negotiation.countered == {"ТК1"}
    assert negotiation.queue == ["ТК2"]
    assert negotiation.pending_rates["ТК2"] == 15_000
    assert not sim.forwarder._dialog_open("Эксп1", "ТК2", cargo.cargo_id)


def test_margin_cut_waits_for_several_low_rate_refusals(engine: WorldEngine) -> None:
    document = default_document()
    document["params"]["low_rate_carriers"] = 2
    _use(engine, document)
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    one = Negotiation("Эксп1", 20, price_asked=True, offered={"ТК1": "only"})
    sim.offers["only"] = _declined(sim, cargo, "only", "low_rate")
    assert sim.forwarder._advance_negotiation("Эксп1", cargo, one) is True
    assert not one.pending_cut and one.next_round_at is not None
    two = Negotiation("Эксп1", 20, price_asked=True, offered={"ТК1": "a", "ТК2": "b"})
    sim.offers["a"] = sim.offers["only"]
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК2", cargo_id=cargo.cargo_id, title="b")
    assert dialog is not None
    sim.offers["b"] = Offer(
        "b", cargo.cargo_id, "Эксп1", "ТК2", 1, 8_000, "declined", reason="low_rate", conversation_id=dialog.conversation_id
    )
    assert sim.forwarder._advance_negotiation("Эксп1", cargo, two) is True
    assert two.pending_cut


def test_first_ask_limit_does_not_change_the_later_queue(engine: WorldEngine) -> None:
    document = default_document()
    document["params"]["first_ask_limit"] = 1
    _use(engine, document)
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    sim._forwarders()
    asks = [item for item in sim.bus.messages.values() if item.envelope and item.envelope.get("type") == "ask_price"]
    assert len(asks) == 1
    assert engine.scenario.find_company("Эксп1").policy.fanout_local == 5
    assert len(sim.forwarder._targets("Эксп1", cargo)) == 3


def test_ready_order_can_prefer_the_lower_rate(engine: WorldEngine) -> None:
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    now = engine.clock.now
    early = Offer("early", cargo.cargo_id, "Эксп1", "ТК1", 1, 20_000, "ready", eta=now + timedelta(hours=2))
    cheap = Offer("cheap", cargo.cargo_id, "Эксп1", "ТК2", 1, 9_000, "ready", eta=now + timedelta(hours=6))
    sim.offers["early"] = early
    sim.offers["cheap"] = cheap
    negotiation = Negotiation("Эксп1", 20, offered={"ТК1": "early", "ТК2": "cheap"})
    assert sim.forwarder._next_ready(negotiation) is early
    document = default_document()
    document["params"]["ready_order"] = "rate"
    _use(engine, document)
    assert sim.forwarder._next_ready(negotiation) is cheap
