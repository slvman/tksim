"""Схема ответа ТК на ставку экспедитора: проверка схемы и то, как её исполняет агент.

Встроенная схема повторяет прежний зашитый порядок шагов. Своя схема компании меняет
поведение этой ТК: числа блоков, порядок проверок, исходы.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

import pytest

from conftest import LOGIC_ALGORITHM, logic_flow
from test_ask_price import _sim as _ask_sim
from test_booking_flow import _fill, _negotiation, _ready_offer, _sim, _texts
from test_phase1_sim import _cargo, _offer
from tksim.agents.carrier import CarrierAgent
from tksim.agents.rules import INSTANT_MARGIN_EXTRA, minimum_rate
from tksim.algorithm import (
    ASK,
    DEFAULT_ALGORITHM,
    MAX_NODES,
    NODE_ID,
    VERSION,
    AlgoParams,
    Algorithm,
    AlgorithmError,
    Node,
    default_document,
    parse_algorithm,
    upgrade_document,
)
from tksim.cargo.ladder import Ladder
from tksim.rates.provider import GapRateProvider
from tksim.scenario import CarrierTuning, with_company_algorithm
from tksim.sim.runner import WorldSim
from tksim.sim.types import Offer
from tksim.world.engine import WorldEngine


def _doc(**changes: Any) -> dict[str, Any]:
    document = default_document()
    document.update(changes)
    return document


def _node(document: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(node for node in document["nodes"] if node["id"] == node_id)


def _relink(document: dict[str, Any], source: str, port: str, target: str) -> None:
    for edge in document["edges"]:
        if edge["from"] == source and edge["port"] == port:
            edge["to"] = target
            return
    document["edges"].append({"from": source, "port": port, "to": target})


def _use(engine: WorldEngine, carrier_id: str, document: dict[str, Any], *, keep: tuple[str, ...] = ()) -> Algorithm:
    """Схема теста у одной ТК. Числа в боевых рублях выключены, кроме тех, что тест задаёт сам (``keep``)."""
    algorithm = logic_flow(parse_algorithm(document), keep)
    engine.scenario = with_company_algorithm(engine.scenario, carrier_id, algorithm)
    return algorithm


def _send(sim: WorldSim, cargo, offer_id: str, rate: float, carrier_id: str = "ТК1"):
    conversation = sim.bus.start(forwarder_id="Эксп1", carrier_id=carrier_id, cargo_id=cargo.cargo_id, title="ETK")
    sim._on_offer(carrier_id, _offer(cargo, offer_id, carrier_id, rate), conversation.conversation_id)
    return sim.offers[offer_id]


# --- Модель ---


def test_builtin_scheme_is_valid_and_keeps_the_old_numbers() -> None:
    assert parse_algorithm(DEFAULT_ALGORITHM.to_dict()) == DEFAULT_ALGORITHM
    assert parse_algorithm(default_document()) == DEFAULT_ALGORITHM
    instant = DEFAULT_ALGORITHM.node("instant")
    assert instant is not None and instant.param("extra") == INSTANT_MARGIN_EXTRA
    # Окно и пауза по умолчанию берутся из настроек компании.
    wait, stall = DEFAULT_ALGORITHM.node("wait"), DEFAULT_ALGORITHM.node("stall")
    assert wait is not None and wait.param("min") is None and wait.param("max") is None
    assert stall is not None and stall.param("limit") is None
    # Блок ожидания один: чего ТК ждёт — его настройка.
    assert wait.type == stall.type == "wait"
    assert wait.param("mode") == "window" and stall.param("mode") == "rival"
    assert AlgoParams().tuning() == CarrierTuning().as_dict()
    for entry in ("price_request", "start", "proposal"):
        assert DEFAULT_ALGORITHM.entry(entry) is not None
    # Входа «Окно ожидания закрылось» нет: продолжение стоит за выходом самого ожидания.
    assert DEFAULT_ALGORITHM.entry("window_closed") is None
    for waiting, after in (("wait", "passes"), ("stall", "after")):
        node = DEFAULT_ALGORITHM.node(waiting)
        assert node is not None and DEFAULT_ALGORITHM.follow(node, "next") == DEFAULT_ALGORITHM.node(after)


def test_scheme_survives_json_round_trip_with_titles_and_flips() -> None:
    document = default_document()
    _node(document, "instant")["title"] = "  Берём   сразу?  "
    _node(document, "instant")["params"]["extra"] = 2.5
    _node(document, "wait")["params"] = {"mode": "window", "min": 5, "max": 15}
    document["params"]["out_direction_margin"] = 14
    algorithm = parse_algorithm(document)
    again = parse_algorithm(algorithm.to_dict())
    assert again == algorithm
    instant = again.node("instant")
    assert instant is not None and instant.title == "Берём сразу?" and instant.param("extra") == 2.5
    assert again.params.out_direction_margin == 14
    leg = again.node("leg")
    assert leg is not None and leg.flip


def test_wait_and_decline_keep_the_side_of_their_exit() -> None:
    """Выход «далее» у «Ожидания» и «Отказа» можно развернуть: это рисунок, на решение не влияет."""
    document = default_document()
    for node_id in ("wait", "stall", "quote_no", "start", "ready"):
        _node(document, node_id)["flip"] = True
    algorithm = parse_algorithm(document)
    for node_id in ("wait", "stall", "quote_no"):
        node = algorithm.node(node_id)
        assert node is not None and node.flip and node.to_dict()["flip"] is True
    # У входа и у ответа без выхода разворачивать нечего.
    for node_id in ("start", "ready"):
        node = algorithm.node(node_id)
        assert node is not None and not node.flip and "flip" not in node.to_dict()
    assert parse_algorithm(algorithm.to_dict()) == algorithm
    plain = parse_algorithm(default_document())
    assert [(edge.source, edge.port, edge.target) for edge in algorithm.edges] == [
        (edge.source, edge.port, edge.target) for edge in plain.edges
    ]


def _with_rival_check(document: dict[str, Any], on_rival: str) -> None:
    """Проверка «Есть диалог выгоднее?» после порога: да — к блоку ``on_rival``, нет — подтвердить."""
    document["nodes"].append({"id": "rival", "type": "rival_better", "x": 1220, "y": 520, "flip": True})
    _relink(document, "recheck", "yes", "rival")
    _relink(document, "rival", "yes", on_rival)
    _relink(document, "rival", "no", "confirm")


def _old_document() -> dict[str, Any]:
    """Встроенная схема, какой её сохраняли раньше: два блока ожидания без выхода и вход после окна."""
    document = default_document()
    extra = {"after", "after_no"}
    document["nodes"] = [node for node in document["nodes"] if node["id"] not in extra]
    document["edges"] = [
        edge for edge in document["edges"] if edge["from"] not in extra | {"wait", "stall"}
    ]
    _with_rival_check(document, "stall")
    document["nodes"].append({"id": "closed", "type": "window_closed", "x": 40, "y": 560})
    document["edges"].append({"from": "closed", "port": "next", "to": "passes"})
    _node(document, "wait").update(type="wait_window", params={"min": 5, "max": 15})
    _node(document, "stall").update(type="stall", params={"max_min": 12})
    return document


def test_old_scheme_is_read_with_continuations_moved_to_the_wait_outputs() -> None:
    """Схемы, сохранённые до объединения, открываются без правки и ведут себя так же."""
    algorithm = parse_algorithm(_old_document())
    wait, stall = algorithm.node("wait"), algorithm.node("stall")
    assert wait is not None and stall is not None
    assert wait.to_dict()["type"] == stall.to_dict()["type"] == "wait"
    assert dict(wait.params) == {"mode": "window", "min": 5, "max": 15, "limit": None}
    assert dict(stall.params) == {"mode": "rival", "min": None, "max": None, "limit": 12}
    # Цепочка прежнего входа «Окно ожидания закрылось» идёт от выхода ожидания, а входа нет.
    assert algorithm.node("closed") is None and algorithm.entry("window_closed") is None
    assert algorithm.follow(wait, "next") == algorithm.node("passes")
    # За паузой — её прежний итог: порог проходит — подтвердить, нет — отказ по ситуации.
    check = algorithm.follow(stall, "next")
    assert check is not None and check.type == "passes_threshold"
    yes, no = algorithm.follow(check, "yes"), algorithm.follow(check, "no")
    assert yes is not None and yes.type == "confirm"
    assert no is not None and no.type == "decline" and no.param("reason") == "auto"
    assert parse_algorithm(algorithm.to_dict()) == algorithm


def test_wait_block_keeps_only_the_numbers_of_its_setting() -> None:
    document = default_document()
    _node(document, "stall")["params"] = {"mode": "rival", "min": 30, "max": 10, "limit": 25}
    stall = parse_algorithm(document).node("stall")
    assert stall is not None
    assert dict(stall.params) == {"mode": "rival", "min": None, "max": None, "limit": 25}


def _broken(name: str) -> dict[str, Any]:
    document = default_document()
    if name == "no_start":
        document["nodes"] = [node for node in document["nodes"] if node["id"] != "start"]
        document["edges"] = [edge for edge in document["edges"] if edge["from"] != "start"]
    elif name == "two_starts":
        document["nodes"].append({"id": "again", "type": "start", "x": 0, "y": 0})
    elif name == "loose_port":
        document["edges"] = [edge for edge in document["edges"] if (edge["from"], edge["port"]) != ("quote", "no")]
    elif name == "ring":
        document["nodes"].append({"id": "extra", "type": "has_trucks", "x": 0, "y": 0})
        _relink(document, "instant", "no", "extra")
        _relink(document, "extra", "yes", "quote")
        _relink(document, "extra", "no", "quote_no")
    elif name == "confirm_before_ready":
        _relink(document, "instant", "yes", "confirm")
    elif name == "window_after_window":
        document["nodes"].append({"id": "again", "type": "wait", "x": 0, "y": 0, "params": {"mode": "window"}})
        _relink(document, "passes", "no", "again")
        _relink(document, "again", "next", "ready_late")
    elif name == "wait_without_exit":
        document["edges"] = [edge for edge in document["edges"] if edge["from"] != "wait"]
    elif name == "ring_through_wait":
        _relink(document, "passes", "no", "quote")
    elif name == "pause_before_deal":
        _node(document, "wait")["params"] = {"mode": "rival"}
    elif name == "window_after_deal":
        _node(document, "stall")["params"] = {"mode": "window"}
    elif name == "bad_wait_mode":
        _node(document, "wait")["params"] = {"mode": "forever"}
    elif name == "ready_without_proposal":
        document["nodes"] = [node for node in document["nodes"] if node["id"] != "proposal"]
        document["edges"] = [edge for edge in document["edges"] if edge["from"] != "proposal"]
    elif name == "edge_into_entry":
        _relink(document, "instant", "no", "proposal")
    elif name == "unknown_type":
        _node(document, "instant")["type"] = "coin_toss"
    elif name == "same_id":
        document["nodes"].append({"id": "quote", "type": "decline", "x": 0, "y": 0})
    elif name == "window_backwards":
        _node(document, "wait")["params"] = {"mode": "window", "min": 30, "max": 10}
    elif name == "window_fraction":
        _node(document, "wait")["params"] = {"mode": "window", "min": 2.5, "max": 10}
    elif name == "window_negative":
        _node(document, "wait")["params"] = {"mode": "window", "min": -1, "max": 10}
    elif name == "bad_reason":
        _node(document, "leg_no")["params"] = {"reason": "bored"}
    elif name == "margin_bounds":
        document["params"]["margin_min"] = 40
    elif name == "zero_idle_step":
        document["params"]["idle_step_hours"] = 0
    elif name == "stray_field":
        document["speed"] = 3
    else:
        raise AssertionError(name)
    return document


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("no_start", "нет входа «Экспедитор назвал ставку»"),
        ("two_starts", "должен быть один"),
        ("loose_port", "не подключён выход «нет»"),
        ("ring", "замкнуты в кольцо"),
        ("confirm_before_ready", "«Подтвердить рейс» стоит после ставки экспедитора"),
        ("window_after_window", "«Ожидание» стоит после окна ожидания, а работает только после ставки экспедитора"),
        ("pause_before_deal", "«Ожидание» стоит после ставки экспедитора, а работает только после предложения сделки"),
        ("window_after_deal", "«Ожидание» стоит после предложения сделки, а работает только после ставки экспедитора"),
        ("bad_wait_mode", "«Чего ждать» — нет такого варианта"),
        ("wait_without_exit", "У блока «Ожидание» не подключён выход «далее»"),
        ("ring_through_wait", "замкнуты в кольцо"),
        ("ready_without_proposal", "нет входа «Экспедитор предложил сделку»"),
        ("edge_into_entry", "связь вести нельзя"),
        ("unknown_type", "Неизвестный тип блока"),
        ("same_id", "Два блока с одним id"),
        ("window_backwards", "«от» больше «до»"),
        ("window_fraction", "нужно целое число"),
        ("window_negative", "нужно целое число ≥ 0"),
        ("bad_reason", "нет такого варианта"),
        ("margin_bounds", "«Маржа не ниже» больше"),
        ("zero_idle_step", "нужно число больше 0"),
        ("stray_field", "Неизвестное поле: speed"),
    ],
)
def test_broken_scheme_is_refused_with_a_reason(name: str, message: str) -> None:
    with pytest.raises(AlgorithmError) as failure:
        parse_algorithm(_broken(name))
    assert message in str(failure.value)


def test_unlinked_block_is_allowed_and_ignored() -> None:
    document = default_document()
    document["nodes"].append({"id": "spare", "type": "has_trucks", "x": 900, "y": 900})
    algorithm = parse_algorithm(document)
    assert algorithm.node("spare") is not None


# --- Исполнение: ставка экспедитора и окно ---


def _threshold_case(engine: WorldEngine) -> tuple[WorldSim, Any, int, int]:
    """Москва → Казань из дома ТК1: порог — маржа 12 п., мгновенный ответ — ещё 5 п. сверху."""
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now)
    sim.add_cargo(cargo)
    cost = sim._trip_cost(cargo, "ТК1", 0)
    assert cost == 10_000
    return sim, cargo, minimum_rate(cost, 12), minimum_rate(cost, 12 + INSTANT_MARGIN_EXTRA)


def test_builtin_scheme_waits_for_the_window_between_threshold_and_instant(engine: WorldEngine) -> None:
    sim, cargo, threshold, instant = _threshold_case(engine)
    waiting = _send(sim, cargo, "o-wait", threshold)
    assert waiting.state == "sent" and sim.boards["ТК1"].offer_ids == ["o-wait"]
    sim._close_board("ТК1")
    assert waiting.state == "ready"

    other = _cargo(engine.clock.now, cargo_id="C-2")
    sim.add_cargo(other)
    assert _send(sim, other, "o-now", instant).state == "ready"
    low = _cargo(engine.clock.now, cargo_id="C-3")
    sim.add_cargo(low)
    declined = _send(sim, low, "o-low", threshold - 1)
    assert declined.state == "declined" and declined.reason == "low_rate"
    assert declined.counter_rate_rub == sim._min_rate("ТК1", low)


def test_block_number_moves_the_instant_answer(engine: WorldEngine) -> None:
    document = default_document()
    _node(document, "instant")["params"]["extra"] = 0
    _use(engine, "ТК1", document)
    sim, cargo, threshold, _instant = _threshold_case(engine)
    assert _send(sim, cargo, "o-1", threshold).state == "ready"
    assert "ТК1" not in sim.boards
    # ТК2 идёт по встроенной схеме (в тестах логики — без нормы круга): чужая правка её не трогает.
    assert sim._company("ТК2").flow == LOGIC_ALGORITHM


def test_scheme_without_window_declines_instead_of_waiting(engine: WorldEngine) -> None:
    document = default_document()
    document["nodes"] = [node for node in document["nodes"] if node["id"] != "wait"]
    document["edges"] = [edge for edge in document["edges"] if edge["from"] != "wait"]
    document["nodes"] += [
        {"id": "no_wait", "type": "decline", "x": 320, "y": 280, "params": {"reason": "low_rate"}},
        {"id": "no_wait_from", "type": "counter", "x": 600, "y": 280},
    ]
    _relink(document, "instant", "no", "no_wait")
    _relink(document, "no_wait", "next", "no_wait_from")
    _use(engine, "ТК1", document)
    sim, cargo, threshold, instant = _threshold_case(engine)
    offer = _send(sim, cargo, "o-1", instant - 1)
    assert offer.state == "declined" and offer.reason == "low_rate"
    assert offer.counter_rate_rub == threshold
    assert _texts(sim, offer.conversation_id)[-1].startswith("Отказ: низкая ставка. Готов от")
    assert "ТК1" not in sim.boards


def test_builtin_scheme_shows_the_counter_after_each_refusal() -> None:
    """За отказом «по ситуации» — проверка причины и встречная, за «низкой ставкой» — сразу встречная."""
    declines = [node for node in DEFAULT_ALGORITHM.nodes if node.type == "decline"]
    taken = [node for node in declines if node.param("reason") == "no_truck"]
    assert len(taken) == 3 and all(DEFAULT_ALGORITHM.follow(node, "next") is None for node in taken)
    declines = [node for node in declines if node not in taken]
    assert len(declines) == 6
    for decline in declines:
        after = DEFAULT_ALGORITHM.follow(decline, "next")
        assert after is not None, decline.node_id
        if decline.param("reason") == "low_rate":
            assert after.type == "counter"
            continue
        assert decline.param("reason") == "auto" and after.type == "is_low_rate"
        counter = DEFAULT_ALGORITHM.follow(after, "yes")
        assert counter is not None and counter.type == "counter"
        # «Нет» пуст: у остальных причин встречной нет, диалог просто закрыт.
        assert DEFAULT_ALGORITHM.follow(after, "no") is None


def test_refusal_without_the_counter_block_names_no_rate(engine: WorldEngine) -> None:
    """Встречная уходит, только если решение дошло до блока «Встречная „Готов от“»."""
    document = default_document()
    document["edges"] = [edge for edge in document["edges"] if edge["from"] != "quote_no"]
    _use(engine, "ТК1", document)
    sim, cargo, threshold, _instant = _threshold_case(engine)
    offer = _send(sim, cargo, "o-1", threshold - 1)
    assert offer.state == "declined" and offer.reason == "low_rate"
    assert offer.counter_rate_rub is None
    assert _texts(sim, offer.conversation_id)[-1] == "Отказ: низкая ставка."


def test_counter_follows_the_reason_check(engine: WorldEngine) -> None:
    """Проверка причины ведёт к встречной по «да». Если встречная стоит за «нет», она не уходит."""
    document = default_document()
    _relink(document, "quote_low", "no", "quote_from")
    document["edges"] = [
        edge for edge in document["edges"] if not (edge["from"] == "quote_low" and edge["port"] == "yes")
    ]
    with pytest.raises(AlgorithmError, match="«Встречная «Готов от»» стоит после отказа, а работает только"):
        parse_algorithm(document)


def test_blocks_after_a_refusal_stay_on_their_stage() -> None:
    # Встречная сразу за отказом «по ситуации»: причина ещё не известна.
    document = default_document()
    _relink(document, "quote_no", "next", "quote_from")
    with pytest.raises(AlgorithmError, match="работает только после отказа «низкая ставка»"):
        parse_algorithm(document)
    # За отказом — только проверка причины и встречная.
    document = default_document()
    _relink(document, "quote_no", "next", "ready")
    with pytest.raises(AlgorithmError, match="«Ответить «Готов»» стоит после отказа"):
        parse_algorithm(document)
    # Проверка причины — только за отказом.
    document = default_document()
    _relink(document, "start", "next", "quote_low")
    with pytest.raises(AlgorithmError, match="«Причина — низкая ставка\\?» стоит после ставки экспедитора"):
        parse_algorithm(document)
    # Причина названа в блоке — встречная может стоять сразу за ним.
    document = default_document()
    _node(document, "quote_no")["params"]["reason"] = "low_rate"
    _relink(document, "quote_no", "next", "quote_from")
    parse_algorithm(document)
    # Причина не «низкая ставка» — до встречной решение не дойдёт и через проверку.
    document = default_document()
    _node(document, "quote_no")["params"]["reason"] = "late"
    algorithm = parse_algorithm(document)
    assert not CarrierAgent._names_counter(algorithm, cast(Node, algorithm.node("quote_no")), "late")


def test_file_saved_before_the_counter_block_keeps_the_counter(engine: WorldEngine) -> None:
    """Схема версии 2 читается с прежним поведением: за каждым отказом встают проверка и встречная."""
    old = default_document()
    gone = {node["id"] for node in old["nodes"] if node["type"] in {"is_low_rate", "counter"}}
    old["nodes"] = [node for node in old["nodes"] if node["id"] not in gone]
    old["edges"] = [edge for edge in old["edges"] if edge["from"] not in gone and edge["to"] not in gone]
    old["version"] = 2
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION and len(upgraded["nodes"]) == len(old["nodes"]) + 11
    assert upgrade_document(upgraded) is upgraded
    algorithm = parse_algorithm(upgraded)
    for decline in (node for node in algorithm.nodes if node.type == "decline"):
        # Отказ «нет машины» на занятый груз встречную не носит: выход пуст.
        if decline.param("reason") == "no_truck":
            assert not CarrierAgent._names_counter(algorithm, decline, "low_rate")
            assert not CarrierAgent._names_counter(algorithm, decline, "no_truck")
            continue
        assert CarrierAgent._names_counter(algorithm, decline, "low_rate"), decline.node_id
        assert not CarrierAgent._names_counter(algorithm, decline, "no_truck")
    # Новые блоки не ложатся на прежние.
    spots = [(node.x, node.y) for node in algorithm.nodes]
    assert all(
        abs(ax - bx) >= 240 or abs(ay - by) >= 90
        for index, (ax, ay) in enumerate(spots)
        for bx, by in spots[index + 1 :]
    )
    _use(engine, "ТК1", upgraded)
    sim, cargo, threshold, _instant = _threshold_case(engine)
    offer = _send(sim, cargo, "o-1", threshold - 1)
    assert offer.reason == "low_rate" and offer.counter_rate_rub == threshold


def test_each_wait_block_continues_by_its_own_output(engine: WorldEngine) -> None:
    """Окно у ТК одно, а продолжение у каждого блока «Ожидание» своё: что стоит за выходом, то и решает."""
    document = default_document()
    document["nodes"] += [
        {"id": "close", "type": "covers_margin", "x": 320, "y": 280, "params": {"extra": 2.0}},
        {"id": "wait_far", "type": "wait", "x": 600, "y": 280, "params": {"mode": "window"}},
        {"id": "far_no", "type": "decline", "x": 600, "y": 400, "params": {"reason": "late"}},
    ]
    _relink(document, "instant", "no", "close")
    _relink(document, "close", "yes", "wait")
    _relink(document, "close", "no", "wait_far")
    _relink(document, "wait", "next", "ready_late")
    _relink(document, "wait_far", "next", "far_no")
    _use(engine, "ТК1", document)
    sim, cargo, threshold, _instant = _threshold_case(engine)
    other = _cargo(engine.clock.now, cargo_id="C-2")
    sim.add_cargo(other)
    near = _send(sim, cargo, "o-near", minimum_rate(10_000, 12 + 2))
    far = _send(sim, other, "o-far", threshold)
    assert near.state == far.state == "sent"
    assert sim.boards["ТК1"].offer_ids == ["o-near", "o-far"]
    sim._close_board("ТК1")
    assert near.state == "ready"
    assert far.state == "declined" and far.reason == "late"


def test_offer_in_the_window_survives_the_removal_of_its_wait_block(engine: WorldEngine) -> None:
    sim, cargo, threshold, _instant = _threshold_case(engine)
    waiting = _send(sim, cargo, "o-wait", threshold)
    assert waiting.state == "sent"
    document = default_document()
    document["nodes"] = [node for node in document["nodes"] if node["id"] != "wait"]
    document["edges"] = [edge for edge in document["edges"] if edge["from"] != "wait"]
    document["nodes"].append({"id": "no_wait", "type": "decline", "x": 320, "y": 280, "params": {"reason": "late"}})
    _relink(document, "instant", "no", "no_wait")
    _use(engine, "ТК1", document)
    # Блока, который поставил опрос в окно, в схеме больше нет: его доводит встроенная схема.
    sim._close_board("ТК1")
    assert waiting.state == "ready"


def test_window_length_comes_from_the_block_or_the_company(engine: WorldEngine) -> None:
    sim, cargo, threshold, _instant = _threshold_case(engine)
    now = engine.clock.now
    _send(sim, cargo, "o-1", threshold)
    assert now <= sim.boards["ТК1"].until <= now + timedelta(minutes=20)

    document = default_document()
    _node(document, "wait")["params"] = {"mode": "window", "min": 7, "max": 7}
    _use(engine, "ТК2", document)
    far = _cargo(now, cargo_id="C-VLG", origin="vlg", dest="rnd", origin_city_id=4, dest_city_id=5)
    sim.add_cargo(far)
    rate = sim._min_rate("ТК2", far)
    assert rate is not None
    offer = _send(sim, far, "o-2", rate, carrier_id="ТК2")
    assert offer.state == "sent"
    assert sim.boards["ТК2"].until == now + timedelta(minutes=7)


def test_explicit_checks_name_the_reason(engine: WorldEngine) -> None:
    """Цепочка «есть машины → успевает свободная машина» с явными причинами вместо отказа «по ситуации»."""
    document = default_document()
    document["nodes"] += [
        {"id": "trucks", "type": "has_trucks", "x": 600, "y": 900},
        {"id": "time", "type": "on_time", "x": 600, "y": 1000},
        {"id": "d_none", "type": "decline", "x": 900, "y": 900, "params": {"reason": "no_truck"}},
        {"id": "d_busy", "type": "decline", "x": 900, "y": 1000, "params": {"reason": "truck_busy"}},
    ]
    _relink(document, "start", "next", "trucks")
    _relink(document, "trucks", "yes", "time")
    _relink(document, "trucks", "no", "d_none")
    _relink(document, "time", "yes", "quote")
    _relink(document, "time", "no", "d_busy")
    _use(engine, "ТК1", document)

    now = engine.clock.now
    busy_until = now + timedelta(days=engine.scenario.cargo.expire_days + 2)
    for index, truck_id in enumerate(("ТК1-2", "ТК1-3", "ТК1-4", "ТК1-5"), start=1):
        assert engine.assign(
            truck_id, f"busy-{index}", origin="msk", dest="kzn", window_from=now, window_to=busy_until
        ).ok
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim.add_cargo(_cargo(now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",)))
    external = _cargo(now, cargo_id="C-EXT")
    sim.add_cargo(external)
    held = _send(sim, external, "o-held", 20_000)
    # Единственная успевающая машина удержана под свой груз: «Успевает к погрузке?» отвечает «нет».
    # Встроенная схема ответила бы «нет машины»; здесь причина — та, что стоит в блоке.
    assert held.state == "declined" and held.reason == "truck_busy"


def test_hold_for_own_cargo_can_be_switched_off(engine: WorldEngine) -> None:
    now = engine.clock.now
    busy_until = now + timedelta(days=engine.scenario.cargo.expire_days + 2)
    for index, truck_id in enumerate(("ТК1-2", "ТК1-3", "ТК1-4", "ТК1-5"), start=1):
        assert engine.assign(
            truck_id, f"busy-{index}", origin="msk", dest="kzn", window_from=now, window_to=busy_until
        ).ok
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim.add_cargo(_cargo(now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",)))
    external = _cargo(now, cargo_id="C-EXT")
    sim.add_cargo(external)
    assert sim._decide("ТК1", external, 20_000) == ("no_truck", None)

    document = default_document()
    document["params"]["hold_for_own_cargo"] = False
    _use(engine, "ТК1", document)
    reason, plan = sim._decide("ТК1", external, 20_000)
    assert reason is None and plan is not None and plan.truck_id == "ТК1-1"


def test_formula_numbers_of_the_scheme_reach_the_truck_margin(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now)
    sim.add_cargo(cargo)
    truck = sim._company_trucks("ТК1")[0]
    assert sim.carrier._truck_margin("ТК1", cargo, truck) == 12

    document = default_document()
    document["params"]["out_direction_margin"] = 20
    _use(engine, "ТК1", document)
    assert sim.carrier._truck_margin("ТК1", cargo, truck) == 20
    document["params"]["margin_max"] = 15
    _use(engine, "ТК1", document)
    assert sim.carrier._truck_margin("ТК1", cargo, truck) == 15
    # Простой: скидка за шаг в 1 час вместо 3, потолок 2 пункта.
    document["params"].update(margin_max=30, idle_step_hours=1, idle_discount_cap=2)
    _use(engine, "ТК1", document)
    engine.advance_to(engine.clock.now + timedelta(hours=1))
    assert sim.carrier._truck_margin("ТК1", cargo, truck) == 19
    engine.advance_to(engine.clock.now + timedelta(hours=4))
    assert sim.carrier._truck_margin("ТК1", cargo, truck) == 18
    assert sim.carrier._truck_margin("ТК2", cargo, sim._company_trucks("ТК2")[0]) <= 12


# --- Исполнение: предложение сделки ---


def _two_ready(engine: WorldEngine) -> tuple[WorldSim, Any, Any, Any, Any]:
    """ТК1 с одной свободной машиной готов на два груза: выгодный A и дешевле B."""
    sim = _sim(engine, ("ТК1",))
    now = engine.clock.now
    for truck in sim._company_trucks("ТК1")[1:]:
        _fill(sim, truck.truck_id)
    rich = _cargo(now, cargo_id="C-A", dest="krd", dest_city_id=120)
    cheap = _cargo(now, cargo_id="C-B", owner_company_id="Эксп2", visibility=("Эксп2",))
    sim.add_cargo(rich)
    sim.add_cargo(cheap)
    a = _ready_offer(sim, rich, "a", "ТК1", "Эксп1", 20_000)
    b = _ready_offer(sim, cheap, "b", "ТК1", "Эксп2", 11_700)
    _negotiation(sim, rich, "Эксп1", {"ТК1": "a"})
    negotiation = _negotiation(sim, cheap, "Эксп2", {"ТК1": "b"})
    assert sim._advance_negotiation("Эксп2", cheap, negotiation)
    assert b.state == "proposed"
    return sim, rich, cheap, a, b


def test_builtin_scheme_stalls_for_a_richer_dialog(engine: WorldEngine) -> None:
    sim, _rich, _cheap, _a, b = _two_ready(engine)
    sim._carriers()
    assert b.state == "proposed" and b.stall_until is not None and "b" in sim.stalled


def test_scheme_without_pause_confirms_at_once(engine: WorldEngine) -> None:
    document = default_document()
    document["nodes"] = [node for node in document["nodes"] if node["id"] != "stall"]
    document["edges"] = [edge for edge in document["edges"] if "stall" not in (edge["from"], edge["to"])]
    _relink(document, "recheck", "yes", "confirm")
    _use(engine, "ТК1", document)
    sim, _rich, cheap, _a, b = _two_ready(engine)
    sim._carriers()
    assert b.state == "agreed" and b.stall_until is None and not sim.stalled
    sim._forwarders()
    assert sim.deals[cheap.cargo_id].truck_id == "ТК1-1"
    engine.audit()


def test_pause_length_comes_from_the_block(engine: WorldEngine) -> None:
    document = default_document()
    _node(document, "stall")["params"] = {"mode": "rival", "limit": 12}
    _use(engine, "ТК1", document)
    sim, _rich, _cheap, _a, b = _two_ready(engine)
    sim._carriers()
    assert b.stall_until is not None
    assert (b.stall_until - engine.clock.now).total_seconds() == 12 * 60


def test_carrier_waits_only_when_the_rival_clears_the_edge(engine: WorldEngine) -> None:
    """Порог — ₽ на машино-день. Меньший выигрыш сделку не откладывает."""
    sim, _rich, _cheap, a, b = _two_ready(engine)
    truck = a.truck_id
    assert truck is not None
    rich_day = sim.carrier._rival_profit(a, truck)
    cheap_day = sim.carrier._rival_profit(b, truck)
    assert rich_day is not None and cheap_day is not None and rich_day > cheap_day
    gap = rich_day - cheap_day
    document = default_document()
    document["params"]["rival_edge_rub"] = gap / 2
    _use(engine, "ТК1", document)
    sim._carriers()
    assert b.state == "proposed" and b.stall_until is not None
    sim._stop_stall(b)
    document["params"]["rival_edge_rub"] = gap
    _use(engine, "ТК1", document)
    assert sim._answer_proposal(b, patient=True)
    assert b.state == "agreed" and b.stall_until is None and "b" not in sim.stalled


def test_day_end_reserve_does_not_shorten_a_morning_pause(engine: WorldEngine) -> None:
    document = default_document()
    document["params"]["reply_reserve_min"] = 25
    _use(engine, "ТК1", document)
    sim, _rich, _cheap, _a, b = _two_ready(engine)
    sim._carriers()
    assert (b.stall_until - engine.clock.now).total_seconds() == 40 * 60


def test_day_end_reserve_shortens_the_rival_pause(engine: WorldEngine) -> None:
    """До 18:00 сорок минут, запас 25: пауза 40 минут режется до 15. Утром она была бы целиком."""
    document = default_document()
    document["params"]["reply_reserve_min"] = 25
    _use(engine, "ТК1", document)
    engine.advance_to(engine.clock.start.replace(hour=17, minute=20))
    sim, _rich, _cheap, _a, b = _two_ready(engine)
    sim._carriers()
    assert b.stall_until is not None
    assert (b.stall_until - engine.clock.now).total_seconds() == 15 * 60


def test_no_reserve_left_confirms_without_waiting(engine: WorldEngine) -> None:
    """Запаса на паузу нет, соперник ещё не подтверждён — ТК отвечает сразу."""
    document = default_document()
    document["params"]["reply_reserve_min"] = 30
    _use(engine, "ТК1", document)
    engine.advance_to(engine.clock.start.replace(hour=17, minute=20))
    sim, _rich, cheap, _a, b = _two_ready(engine)
    engine.advance_to(engine.clock.start.replace(hour=17, minute=50))
    sim._carriers()
    assert b.state == "agreed" and b.stall_until is None
    sim._forwarders()
    assert sim.deals[cheap.cargo_id].truck_id == "ТК1-1"


def test_day_end_reserve_shortens_a_new_window_and_not_the_rate(engine: WorldEngine) -> None:
    """Окно режется при открытии. Ставка ниже порога вечером отказывает так же, как утром."""
    document = default_document()
    document["params"]["reply_reserve_min"] = 25
    _node(document, "wait")["params"] = {"mode": "window", "min": 30, "max": 30}
    _use(engine, "ТК1", document)
    engine.advance_to(engine.clock.start.replace(hour=17, minute=20))
    sim, cargo, _morning, _instant = _threshold_case(engine)
    threshold = sim._min_rate("ТК1", cargo)
    assert threshold is not None
    now = engine.clock.now
    waiting = _send(sim, cargo, "o-pm", threshold)
    assert waiting.state == "sent"
    assert sim.boards["ТК1"].until == now + timedelta(minutes=15)
    low = _cargo(engine.clock.now, cargo_id="C-LOW")
    sim.add_cargo(low)
    declined = _send(sim, low, "o-low", threshold - 1)
    assert declined.state == "declined" and declined.reason == "low_rate"
    assert declined.counter_rate_rub == threshold


def test_no_time_for_the_window_answers_now_without_changing_the_threshold(engine: WorldEngine) -> None:
    document = default_document()
    document["params"]["reply_reserve_min"] = 30
    _node(document, "wait")["params"] = {"mode": "window", "min": 20, "max": 20}
    _use(engine, "ТК1", document)
    engine.advance_to(engine.clock.start.replace(hour=17, minute=35))
    sim, cargo, _morning, _instant = _threshold_case(engine)
    threshold = sim._min_rate("ТК1", cargo)
    assert threshold is not None
    ready = _send(sim, cargo, "o-now", threshold)
    assert ready.state == "ready" and "ТК1" not in sim.boards
    low = _cargo(engine.clock.now, cargo_id="C-LOW")
    sim.add_cargo(low)
    declined = _send(sim, low, "o-low", threshold - 1)
    assert declined.state == "declined" and declined.reason == "low_rate"
    assert declined.counter_rate_rub == threshold
    document["params"]["reply_reserve_min"] = 1.5
    with pytest.raises(AlgorithmError, match="Запас до конца дня"):
        parse_algorithm(document)


def test_what_follows_the_pause_is_set_by_the_scheme(engine: WorldEngine) -> None:
    """После ожидания решение идёт по выходу блока, а не возвращается ко входу."""
    document = default_document()
    document["nodes"].append(
        {"id": "busy", "type": "decline", "x": 1500, "y": 520, "params": {"reason": "truck_busy"}}
    )
    _relink(document, "stall", "next", "busy")
    _use(engine, "ТК1", document)
    sim, _rich, cheap, a, b = _two_ready(engine)
    sim._carriers()
    assert b.state == "proposed" and b.stall_node == "stall" and "b" in sim.stalled
    # Соперник отпал. Встроенная схема подтвердила бы рейс; здесь за ожиданием стоит отказ.
    sim._send_release(a)
    sim._carriers()
    assert b.state == "declined" and b.reason == "truck_busy"
    assert b.stall_until is None and b.stall_node is None and not sim.stalled
    assert cheap.cargo_id not in sim.deals


def test_builtin_pause_checks_the_rival_itself(engine: WorldEngine) -> None:
    """Проверки «Есть диалог выгоднее?» во встроенной схеме нет: соперника смотрит само ожидание."""
    assert all(node.type != "rival_better" for node in DEFAULT_ALGORITHM.nodes)
    sim, _rich, cheap, a, b = _two_ready(engine)
    sim._carriers()
    assert b.state == "proposed" and b.stall_until is not None
    sim._send_release(a)
    sim._carriers()
    assert b.state == "agreed" and b.stall_until is None and not sim.stalled
    sim._forwarders()
    assert sim.deals[cheap.cargo_id].truck_id == "ТК1-1"
    engine.audit()


def test_scheme_that_declines_a_contested_truck(engine: WorldEngine) -> None:
    document = default_document()
    document["nodes"].append(
        {"id": "busy", "type": "decline", "x": 940, "y": 640, "params": {"reason": "truck_busy"}}
    )
    document["nodes"] = [node for node in document["nodes"] if node["id"] != "stall"]
    document["edges"] = [edge for edge in document["edges"] if "stall" not in (edge["from"], edge["to"])]
    _with_rival_check(document, "busy")
    _use(engine, "ТК1", document)
    sim, _rich, _cheap, a, b = _two_ready(engine)
    sim._carriers()
    assert b.state == "declined" and b.reason == "truck_busy"
    assert _texts(sim, b.conversation_id)[-1] == "Отказ: машина занята."
    assert a.state == "ready"


def test_confirm_right_after_the_proposal_still_picks_a_truck(engine: WorldEngine) -> None:
    """«Подтвердить рейс» без проверок перед ним: ТК сама берёт подходящую машину."""
    document = default_document()
    _relink(document, "proposal", "next", "confirm")
    _use(engine, "ТК1", document)
    sim = _sim(engine, ("ТК1",))
    cargo = _cargo(engine.clock.now, cargo_id="C-ONE", price_rub=14_000.0)
    sim.add_cargo(cargo)
    offer = _ready_offer(sim, cargo, "o", "ТК1", "Эксп1", 12_000)
    negotiation = _negotiation(sim, cargo, "Эксп1", {"ТК1": "o"})
    assert sim._advance_negotiation("Эксп1", cargo, negotiation)
    sim._carriers()
    assert offer.state == "agreed" and offer.truck_id is not None
    sim._forwarders()
    assert cargo.cargo_id in sim.deals
    engine.audit()


# --- Вход «Экспедитор запросил ставку» ---


def _without_ask(document: dict[str, Any]) -> dict[str, Any]:
    """Схема, какой её сохраняли до входа «Экспедитор запросил ставку»."""
    gone = {node["id"] for node in document["nodes"] if node["id"].startswith("ask")}
    document["nodes"] = [node for node in document["nodes"] if node["id"] not in gone]
    document["edges"] = [edge for edge in document["edges"] if edge["from"] not in gone]
    return document


def _asked(engine: WorldEngine, document: dict[str, Any] | None = None):
    """Запрос цены Москва → Казань у ТК1: по встроенной схеме она называет 11 200 ₽."""
    sim, _cargo_asked = _ask_sim(engine, price=12_500)
    if document is not None:
        _use(engine, "ТК1", document)
    sim._settle()
    return sim.offers["O-C-ASK-1-1"]


def test_builtin_scheme_draws_the_price_request_chain() -> None:
    entry = DEFAULT_ALGORITHM.entry("price_request")
    assert entry is not None and entry.block.opens == ASK
    free = DEFAULT_ALGORITHM.follow(entry, "next")
    assert free is not None and free.type == "cargo_free"
    taken = DEFAULT_ALGORITHM.follow(free, "no")
    assert taken is not None and taken.type == "decline" and taken.param("reason") == "no_truck"
    chain = [free]
    for port in ("yes", "yes", "no"):
        step = DEFAULT_ALGORITHM.follow(chain[-1], port)
        assert step is not None
        chain.append(step)
    assert [node.type for node in chain] == ["cargo_free", "on_time", "poll_round_leg", "quote"]
    # Отдельной проверки «Машина свободна от своего груза?» нет: свободную машину ищет «Успевает к погрузке?».
    assert all(node.type != "not_held" for node in DEFAULT_ALGORITHM.nodes)
    waiting = DEFAULT_ALGORITHM.follow(chain[2], "yes")
    assert waiting is not None and waiting.type == "await_leg"
    for check in chain[1:2]:
        refusal = DEFAULT_ALGORITHM.follow(check, "no")
        assert refusal is not None and refusal.type == "decline" and refusal.param("reason") == "auto"


def test_price_request_blocks_stay_on_their_stage() -> None:
    document = default_document()
    _relink(document, "quote", "yes", "ask_quote")
    with pytest.raises(AlgorithmError, match="«Назвать ставку» стоит после ставки экспедитора"):
        parse_algorithm(document)
    document = default_document()
    _relink(document, "ask_poll", "no", "ready")
    with pytest.raises(AlgorithmError, match="работает только после ставки экспедитора или после окна ожидания"):
        parse_algorithm(document)


def test_old_scheme_gets_the_price_request_chain_once() -> None:
    old = _without_initiative(_without_ask(default_document()))
    old["version"] = 1
    old["nodes"].append({"id": "ask", "type": "has_trucks", "x": 900, "y": 900})
    upgraded = upgrade_document(old)
    # Десять блоков запроса ставки и восемнадцать — диалога, который начинает ТК:
    # перед «Везти своей машиной» стоят выезд и поиск обратного груза,
    # перед сделкой одним рейсом — свежесть опроса и повторный запрос ставки,
    # за ней — «Назвать свою ставку».
    # Ещё два — вход «Машина остаётся без рейса» и «Искать продолжение».
    assert upgraded["version"] == VERSION and len(old["nodes"]) + 10 + 18 + 2 == len(upgraded["nodes"])
    algorithm = parse_algorithm(upgraded)
    entry = algorithm.entry("price_request")
    # Занятый id не перетирается, цепочка встаёт слева от блоков схемы.
    assert entry is not None and entry.node_id == "ask_2" and entry.x == 40 - 1180
    assert upgrade_document(upgraded) is upgraded
    # Нынешняя версия без входа — вход убрали намеренно.
    removed = _without_ask(default_document())
    assert upgrade_document(removed) is removed
    assert parse_algorithm(removed).entry("price_request") is None


def test_price_request_follows_the_scheme(engine: WorldEngine) -> None:
    quoted = _asked(engine)
    assert quoted.counter_rate_rub == 11_200
    assert quoted.state in {"quoted", "released"}


def test_scheme_without_the_entry_answers_by_the_builtin_chain(engine: WorldEngine) -> None:
    quoted = _asked(engine, _without_ask(default_document()))
    assert quoted.counter_rate_rub == 11_200


def test_changed_price_request_chain_changes_the_answer(engine: WorldEngine) -> None:
    document = default_document()
    _node(document, "ask_time_no")["params"]["reason"] = "truck_busy"
    _relink(document, "ask", "next", "ask_time_no")
    refused = _asked(engine, document)
    assert refused.state == "declined" and refused.reason == "truck_busy" and refused.counter_rate_rub is None


def test_wait_for_leg_without_a_question_names_the_rate(engine: WorldEngine) -> None:
    document = default_document()
    _relink(document, "ask", "next", "ask_wait")
    quoted = _asked(engine, document)
    assert quoted.counter_rate_rub == 11_200


# --- Диалог, который начинает ТК ---


def _without_initiative(document: dict[str, Any]) -> dict[str, Any]:
    """Схема, какой её сохраняли до цепочек диалога от ТК."""
    gone = {node["id"] for node in document["nodes"] if node["id"].startswith(("own", "answer", "idle"))}
    document["nodes"] = [node for node in document["nodes"] if node["id"] not in gone]
    document["edges"] = [edge for edge in document["edges"] if edge["from"] not in gone]
    return document


def _envelopes(sim: WorldSim, kind: str) -> list[dict[str, Any]]:
    return [
        message.envelope
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == kind
    ]


def _own_and_remembered(
    engine: WorldEngine,
    document: dict[str, Any] | None = None,
    *,
    back_rate: float = 10_501,
    own_price: float = 10_501,
):
    """ТК1 помнит обратный груз экспедитора, и у неё появляется свой груз в ту сторону, откуда он едет."""
    if document is not None:
        _use(engine, "ТК1", document)
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now

    def flat(**fields: Any):
        price = float(fields.pop("price_rub", 10_000))
        ladder = Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price)
        return _cargo(now, price_rub=price, ladder=ladder, **fields)

    back = flat(cargo_id="C-BACK", origin="kzn", dest="msk", origin_city_id=80, dest_city_id=3611)
    sim.add_cargo(back)
    _send(sim, back, "back", back_rate)
    sim.add_cargo(flat(cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",), price_rub=own_price))
    return sim


def _answered(sim: WorldSim) -> None:
    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")


def test_builtin_scheme_draws_the_chains_the_carrier_starts() -> None:
    algorithm = DEFAULT_ALGORITHM
    own, answer = algorithm.entry("own_cargo"), algorithm.entry("leg_answer")
    assert own is not None and answer is not None

    def step(node_id: str, port: str) -> str:
        target = algorithm.follow(algorithm.node(node_id), port)  # type: ignore[arg-type]
        assert target is not None
        return target.type

    assert step(own.node_id, "next") == "close_known_pair"
    assert step("own_known", "yes") == "done" and step("own_known", "no") == "propose_known"
    assert step("own_solos", "next") == "ask_leg"
    # Прежде чем везти одним рейсом — выезд из города выгрузки; ставки ниже себестоимости — искать обратный груз.
    assert step("own_ask", "yes") == "await_answer" and step("own_ask", "no") == "exit_pays"
    assert step("own_exit", "yes") == "own_trip" and step("own_exit", "no") == "seek_return"
    assert step("own_seek", "next") == "own_trip"
    assert step(answer.node_id, "next") == "leg_valid"
    assert step("answer_valid", "yes") == "close_pair" and step("answer_valid", "no") == "done"
    assert step("answer_pair", "yes") == "done" and step("answer_pair", "no") == "rate_fresh"
    assert step("answer_fresh", "yes") == "propose_solo" and step("answer_fresh", "no") == "refresh_rate"
    quote_no = algorithm.follow(algorithm.node("quote"), "no")
    assert quote_no is not None and quote_no.type == "same_tick_round"
    assert step(quote_no.node_id, "yes") == "close_same_tick"
    assert step(quote_no.node_id, "no") == "decline"
    # Новые блоки не перекрывают прежние цепочки.
    spots = [(node.x, node.y) for node in algorithm.nodes]
    assert len(set(spots)) == len(spots)


def test_blocks_of_the_carrier_dialog_stay_on_their_stage() -> None:
    document = default_document()
    _relink(document, "own", "next", "ask_quote")
    with pytest.raises(AlgorithmError, match="в решении по своему грузу"):
        parse_algorithm(document)
    document = default_document()
    _relink(document, "answer", "next", "own_trip")
    with pytest.raises(AlgorithmError, match="после ответа на вопрос ТК"):
        parse_algorithm(document)
    document = default_document()
    _relink(document, "start", "next", "own_ask")
    with pytest.raises(AlgorithmError, match="работает только в решении по своему грузу"):
        parse_algorithm(document)


def test_saved_scheme_asks_again_before_a_stale_solo_deal() -> None:
    """Файл версии 8 получает проверку перед предложением. Версия 9 без неё её не возвращает."""
    bare = {
        "version": 8,
        "nodes": [
            {"id": "answer", "type": "leg_answer", "x": 40, "y": 40},
            {"id": "solo", "type": "propose_solo", "x": 320, "y": 40},
        ],
        "edges": [{"from": "answer", "port": "next", "to": "solo"}],
    }
    document = upgrade_document(bare)
    fresh = next(node["id"] for node in document["nodes"] if node["type"] == "rate_fresh")
    ask = next(node["id"] for node in document["nodes"] if node["type"] == "refresh_rate")
    links = {(edge["from"], edge["port"]): edge["to"] for edge in document["edges"]}
    assert links[("answer", "next")] == fresh
    assert links[(fresh, "yes")] == "solo"
    assert links[(fresh, "no")] == ask
    assert upgrade_document(document) is document
    removed = {"version": VERSION, "nodes": list(bare["nodes"]), "edges": list(bare["edges"])}
    assert upgrade_document(removed) is removed


def test_file_saved_before_the_carrier_dialog_gets_its_chains_once() -> None:
    old = _without_initiative(default_document())
    old["version"] = 3
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION and parse_algorithm(upgraded) == DEFAULT_ALGORITHM
    assert upgrade_document(upgraded) is upgraded
    # Нынешняя версия без входов — их убрали намеренно: решает встроенная цепочка.
    removed = _without_initiative(default_document())
    assert upgrade_document(removed) is removed
    assert parse_algorithm(removed).entry("own_cargo") is None


def _without_cargo_free(document: dict[str, Any]) -> dict[str, Any]:
    """Схема, какой её сохраняли до ветки «Груз ещё свободен?»."""
    free_ids = {node["id"] for node in document["nodes"] if node["type"] == "cargo_free"}
    yes = {edge["from"]: edge["to"] for edge in document["edges"] if edge["from"] in free_ids and edge["port"] == "yes"}
    no = {edge["to"] for edge in document["edges"] if edge["from"] in free_ids and edge["port"] == "no"}
    for edge in document["edges"]:
        if edge["to"] in free_ids and edge["port"] == "next":
            edge["to"] = yes[edge["to"]]
    gone = free_ids | no
    document["nodes"] = [node for node in document["nodes"] if node["id"] not in gone]
    document["edges"] = [edge for edge in document["edges"] if edge["from"] not in gone and edge["to"] not in gone]
    return document


def test_saved_default_before_the_cargo_branch_gets_it() -> None:
    """Схема «по умолчанию» версии 5 при чтении получает «Груз ещё свободен?» после трёх входов."""
    old = _without_cargo_free(default_document())
    old["version"] = 5
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    algorithm = parse_algorithm(upgraded)
    expected = {
        "price_request": "on_time",
        "start": "covers_quote",
        "proposal": "round_named",
    }
    for entry, yes_type in expected.items():
        node = algorithm.entry(entry)
        assert node is not None
        check = algorithm.follow(node, "next")
        assert check is not None and check.type == "cargo_free"
        refused = algorithm.follow(check, "no")
        carried = algorithm.follow(check, "yes")
        assert refused is not None and refused.type == "decline" and refused.param("reason") == "no_truck"
        assert carried is not None and carried.type == yes_type
    assert upgrade_document(upgraded) is upgraded
    spots = [(node.x, node.y) for node in algorithm.nodes]
    assert all(
        abs(ax - bx) >= 240 or abs(ay - by) >= 90
        for index, (ax, ay) in enumerate(spots)
        for bx, by in spots[index + 1 :]
    )


def test_version_five_long_entry_id_keeps_a_valid_taken_id() -> None:
    """Id входа на 40 символов: суффикс `_taken` не вылезает за NODE_ID, даже если такой id уже занят."""
    entry = "a" * 40
    taken = f"{'a' * 34}_taken"
    document = {
        "version": 5,
        "nodes": [
            {"id": entry, "type": "start", "x": 0, "y": 0},
            {"id": "stop", "type": "decline", "x": 0, "y": 160, "params": {"reason": "auto"}},
            {"id": taken, "type": "has_trucks", "x": 280, "y": 0},
        ],
        "edges": [{"from": entry, "port": "next", "to": "stop"}],
    }
    parse_algorithm(document)
    upgraded = upgrade_document(document)
    algorithm = parse_algorithm(upgraded)
    assert all(NODE_ID.fullmatch(node.node_id) for node in algorithm.nodes)
    check = algorithm.follow(cast(Node, algorithm.entry("start")), "next")
    assert check is not None and check.type == "cargo_free" and NODE_ID.fullmatch(check.node_id)
    refusal = algorithm.follow(check, "no")
    assert refusal is not None and refusal.type == "decline"
    assert refusal.node_id != taken and NODE_ID.fullmatch(refusal.node_id)


def test_version_five_keeps_a_removed_counter() -> None:
    """Файл версии 5 со снятой встречной получает только проверку груза, не «Готов от»."""
    document = {
        "version": 5,
        "nodes": [
            {"id": "start", "type": "start", "x": 0, "y": 0},
            {"id": "low", "type": "decline", "x": 0, "y": 160, "params": {"reason": "low_rate"}},
        ],
        "edges": [{"from": "start", "port": "next", "to": "low"}],
    }
    upgraded = upgrade_document(document)
    algorithm = parse_algorithm(upgraded)
    low = algorithm.node("low")
    assert low is not None and algorithm.follow(low, "next") is None
    assert all(node.type != "counter" for node in algorithm.nodes)
    check = algorithm.follow(cast(Node, algorithm.entry("start")), "next")
    assert check is not None and check.type == "cargo_free"


def test_version_five_at_the_node_cap_still_opens() -> None:
    """120 блоков и три входа: шесть блоков проверки груза и два блока выезда не делают файл нечитаемым."""
    nodes: list[dict[str, Any]] = [
        {"id": "start", "type": "start", "x": 0, "y": 0},
        {"id": "stop", "type": "decline", "x": 0, "y": 160, "params": {"reason": "no_truck"}},
        {"id": "ask", "type": "price_request", "x": 600, "y": 0},
        {"id": "named", "type": "quote", "x": 600, "y": 160},
        {"id": "deal", "type": "proposal", "x": 1200, "y": 0},
        {"id": "yes", "type": "confirm", "x": 1200, "y": 160},
    ]
    edges = [
        {"from": "start", "port": "next", "to": "stop"},
        {"from": "ask", "port": "next", "to": "named"},
        {"from": "deal", "port": "next", "to": "yes"},
    ]
    nodes += [
        {"id": f"s{index}", "type": "has_trucks", "x": 2000, "y": index * 100}
        for index in range(MAX_NODES - len(nodes))
    ]
    assert len(nodes) == MAX_NODES
    document = {"version": 5, "nodes": nodes, "edges": edges}
    parse_algorithm(document)
    upgraded = upgrade_document(document)
    # Ещё два блока — вход «Машина остаётся без рейса» и «Искать продолжение».
    assert len(upgraded["nodes"]) == MAX_NODES + 8 + 2
    parse_algorithm(upgraded)


def test_version_six_at_the_node_cap_with_many_leg_closes_still_opens() -> None:
    """120 блоков и девять закрытий плеча: проверка перед каждым, файл открывается."""
    nodes: list[dict[str, Any]] = [
        {"id": "start", "type": "start", "x": 0, "y": 0},
        {"id": "stop", "type": "decline", "x": 280, "y": 0, "params": {"reason": "no_truck"}},
        {"id": "deal", "type": "proposal", "x": 0, "y": 160},
        {"id": "yes", "type": "confirm", "x": 280, "y": 160},
    ]
    edges = [
        {"from": "start", "port": "next", "to": "stop"},
        {"from": "deal", "port": "next", "to": "leg0"},
    ]
    for index in range(9):
        close = f"leg{index}"
        nodes.append({"id": close, "type": "close_round_leg", "x": 0, "y": 400 + index * 120})
        nodes.append(
            {
                "id": f"no{index}",
                "type": "decline",
                "x": 280,
                "y": 400 + index * 120,
                "params": {"reason": "low_rate"},
            }
        )
        edges.append({"from": close, "port": "yes", "to": "yes" if index == 8 else f"leg{index + 1}"})
        edges.append({"from": close, "port": "no", "to": f"no{index}"})
    nodes += [
        {"id": f"s{index}", "type": "has_trucks", "x": 2000, "y": index * 100}
        for index in range(MAX_NODES - len(nodes))
    ]
    assert len(nodes) == MAX_NODES
    document = {"version": 6, "nodes": nodes, "edges": edges}
    parse_algorithm(document)
    upgraded = upgrade_document(document)
    assert len(upgraded["nodes"]) == MAX_NODES + 9 + 2
    parse_algorithm(upgraded)


def test_scheme_without_the_cargo_branch_still_refuses(engine: WorldEngine) -> None:
    """Ветку стёрли и сохранили: занятый груз всё равно получает отказ, не тишину."""
    document = default_document()
    _relink(document, "start", "next", "quote")
    _use(engine, "ТК1", document)
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now, cargo_id="C-GONE")
    sim.add_cargo(cargo)
    cargo.state = "assigned"
    offer = _send(sim, cargo, "o-gone", 20_000)
    assert offer.state == "declined" and offer.reason == "no_truck"


def test_saved_default_before_the_same_tick_close_gets_the_branch() -> None:
    """Схема «по умолчанию» версии 4 при чтении получает круг этого тика перед отказом."""
    old = default_document()
    gone = {node["id"] for node in old["nodes"] if node["type"] in {"same_tick_round", "close_same_tick"}}
    old["nodes"] = [node for node in old["nodes"] if node["id"] not in gone]
    old["edges"] = [edge for edge in old["edges"] if edge["from"] not in gone and edge["to"] not in gone]
    old["edges"].append({"from": "quote", "port": "no", "to": "quote_no"})
    old["version"] = 4
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    algorithm = parse_algorithm(upgraded)
    check = algorithm.follow(algorithm.node("quote"), "no")
    assert check is not None and check.type == "same_tick_round"
    closed = algorithm.follow(check, "yes")
    refused = algorithm.follow(check, "no")
    assert closed is not None and closed.type == "close_same_tick"
    assert refused is not None and refused.type == "decline"
    assert upgrade_document(upgraded) is upgraded


def test_quote_check_after_the_window_stays_without_the_same_tick_branch() -> None:
    """«Готов от» после окна ожидания не получает блок, который там стоять не может."""
    old = default_document()
    gone = {node["id"] for node in old["nodes"] if node["type"] in {"same_tick_round", "close_same_tick"}}
    old["nodes"] = [node for node in old["nodes"] if node["id"] not in gone]
    old["edges"] = [edge for edge in old["edges"] if edge["from"] not in gone and edge["to"] not in gone]
    old["edges"].append({"from": "quote", "port": "no", "to": "quote_no"})
    old["nodes"] += [
        {"id": "late_quote", "type": "covers_quote", "x": 320, "y": 880},
        {"id": "late_no", "type": "decline", "x": 600, "y": 880, "params": {"reason": "auto"}},
    ]
    _relink(old, "wait", "next", "late_quote")
    old["edges"] += [
        {"from": "late_quote", "port": "yes", "to": "passes"},
        {"from": "late_quote", "port": "no", "to": "late_no"},
    ]
    old["version"] = 4
    upgraded = upgrade_document(old)
    algorithm = parse_algorithm(upgraded)
    late = algorithm.node("late_quote")
    assert late is not None and algorithm.follow(late, "no") is not None
    assert algorithm.follow(late, "no").type == "decline"  # type: ignore[union-attr]
    arrival = algorithm.follow(algorithm.node("quote"), "no")
    assert arrival is not None and arrival.type == "same_tick_round"


def _without_round_lift(document: dict[str, Any]) -> dict[str, Any]:
    """Схема, какой её сохраняли до проверки «Второе плечо растит прибыль?»."""
    lift_ids = {node["id"] for node in document["nodes"] if node["type"] == "lifts_round_profit"}
    yes = {edge["from"]: edge["to"] for edge in document["edges"] if edge["from"] in lift_ids and edge["port"] == "yes"}
    for edge in document["edges"]:
        if edge["to"] in lift_ids:
            edge["to"] = yes[edge["to"]]
    document["nodes"] = [node for node in document["nodes"] if node["id"] not in lift_ids]
    document["edges"] = [edge for edge in document["edges"] if edge["from"] not in lift_ids and edge["to"] not in lift_ids]
    return document


def test_default_scheme_takes_the_second_leg_only_after_the_profit_check() -> None:
    """Второе плечо на схеме — только после «Второе плечо растит прибыль?». Процента в блоке нет."""
    algorithm = DEFAULT_ALGORITHM
    named = algorithm.node("round")
    assert named is not None and named.type == "round_named"
    check = algorithm.follow(named, "yes")
    assert check is not None and check.type == "lifts_round_profit" and not check.params
    closed = algorithm.follow(check, "yes")
    refused = algorithm.follow(check, "no")
    assert closed is not None and closed.type == "close_round_leg"
    assert refused is not None and refused.type == "decline" and refused.param("reason") == "low_rate"
    assert "20" not in check.block.hint


def test_saved_default_before_the_profit_check_gets_it() -> None:
    """Схема «по умолчанию» версии 6 при чтении получает проверку прибавки перед закрытием плеча."""
    old = _without_round_lift(default_document())
    old["version"] = 6
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    algorithm = parse_algorithm(upgraded)
    named = algorithm.node("round")
    assert named is not None
    check = algorithm.follow(named, "yes")
    assert check is not None and check.type == "lifts_round_profit" and not check.params
    closed = algorithm.follow(check, "yes")
    refused = algorithm.follow(check, "no")
    assert closed is not None and closed.type == "close_round_leg"
    assert refused is not None and refused.type == "decline" and refused.param("reason") == "low_rate"
    assert upgrade_document(upgraded) is upgraded
    spots = [(node.x, node.y) for node in algorithm.nodes]
    assert all(
        abs(ax - bx) >= 240 or abs(ay - by) >= 90
        for index, (ax, ay) in enumerate(spots)
        for bx, by in spots[index + 1 :]
    )


def test_current_scheme_without_the_profit_check_keeps_the_removal() -> None:
    """Файл нынешней версии без проверки её не получает: её сняли намеренно."""
    current = _without_round_lift(default_document())
    assert upgrade_document(current) is current
    algorithm = parse_algorithm(current)
    named = algorithm.node("round")
    assert named is not None and algorithm.follow(named, "yes") is not None
    assert algorithm.follow(named, "yes").type == "close_round_leg"  # type: ignore[union-attr]


def test_own_cargo_follows_the_scheme_into_a_round(engine: WorldEngine) -> None:
    sim = _own_and_remembered(engine)
    assert sim._own_and_shared()
    assert len(_envelopes(sim, "round_ask")) == 1 and sim.deals == {}
    _answered(sim)
    assert set(sim.deals) == {"C-OWN", "C-BACK"}
    assert sim.deals["C-OWN"].truck_id == sim.deals["C-BACK"].truck_id


def test_stale_confirmed_pair_keeps_the_own_cargo_until_the_new_rate(engine: WorldEngine) -> None:
    """Круг уже собирается, но опрос старый: свой груз не уезжает один, пока не придёт новая ставка."""
    sim = _own_and_remembered(engine, own_price=20_000, back_rate=14_000)
    sim.carrier._answered[("ТК1", "back")] = (True, 14_000.0)
    sim.carrier._rate_at[("ТК1", "back")] = engine.clock.now - timedelta(hours=2)
    asks = len(_envelopes(sim, "round_ask"))
    sim._own_and_shared()
    assert "C-OWN" not in sim.deals and "C-BACK" not in sim.deals
    sent = _envelopes(sim, "round_ask")
    assert len(sent) == asks + 1
    assert sent[-1]["offer_id"] == "back"
    assert sim.carrier._cargo_on_refresh_hold("ТК1", "C-OWN")
    _answered(sim)
    assert not sim.carrier._cargo_on_refresh_hold("ТК1", "C-OWN")
    sim._own_and_shared()
    assert set(sim.deals) == {"C-OWN", "C-BACK"}
    assert sim.deals["C-OWN"].pair_cargo_id == "C-BACK"
    assert sim.deals["C-BACK"].pair_cargo_id == "C-OWN"


def test_closed_dialog_drops_the_refresh_and_releases_other_offers(engine: WorldEngine) -> None:
    """Закрытый диалог не оставляет ожидание опроса: другие предложения ТК снова разбираются."""
    sim = _own_and_remembered(engine)
    offer = sim.offers["back"]
    offer.ask_price = True
    offer.state = "quoted"
    sim.carrier._refresh[f"refresh:{offer.offer_id}"] = ("ТК1", offer.offer_id)
    sim.carrier._refresh_hold[("ТК1", offer.offer_id)] = {"C-OWN"}
    other = _cargo(engine.clock.now, cargo_id="C-OTHER", price_rub=30_000)
    sim.add_cargo(other)
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-OTHER", title="ETK")
    assert dialog is not None
    waiting = Offer(
        "other",
        "C-OTHER",
        "Эксп1",
        "ТК1",
        1,
        30_000,
        "sent",
        conversation_id=dialog.conversation_id,
    )
    sim.offers[waiting.offer_id] = waiting
    sim.carrier._waiting_offers.append(waiting.offer_id)
    assert offer.conversation_id is not None
    sim.bus.close(offer.conversation_id)
    assert sim.carrier._question_open("ТК1") is False
    assert sim.carrier._refresh == {}
    assert ("ТК1", offer.offer_id) not in sim.carrier._refresh_hold
    # Пары в памяти нет: если ожидание снято, предложение разбирается, а не остаётся sent.
    sim.carrier.memory.clear()
    sim._read_inbox("ТК1")
    assert waiting.state != "sent"
    assert waiting.offer_id not in sim.carrier._waiting_offers


def test_scheme_without_the_carrier_entries_decides_by_the_builtin_chains(engine: WorldEngine) -> None:
    sim = _own_and_remembered(engine, _without_initiative(default_document()))
    assert sim._own_and_shared()
    assert len(_envelopes(sim, "round_ask")) == 1
    _answered(sim)
    assert set(sim.deals) == {"C-OWN", "C-BACK"}


def test_scheme_that_never_asks_carries_its_cargo_alone(engine: WorldEngine) -> None:
    document = default_document()
    _relink(document, "own", "next", "own_trip")
    sim = _own_and_remembered(engine, document, own_price=30_000)
    sim._own_and_shared()
    assert _envelopes(sim, "round_ask") == []
    assert set(sim.deals) == {"C-OWN"} and sim.deals["C-OWN"].pair_cargo_id is None


def test_scheme_that_ignores_the_answer_closes_the_round_on_the_next_step(engine: WorldEngine) -> None:
    document = default_document()
    _relink(document, "answer", "next", "answer_gone")
    sim = _own_and_remembered(engine, document, own_price=30_000)
    assert sim._own_and_shared()
    _answered(sim)
    # Круг по ответу не закрывали: сделок нет. Ставка при этом подтверждена.
    assert sim.deals == {} and _envelopes(sim, "propose_deal") == []
    # На следующем шаге цепочка своего груза закрывает круг по подтверждённой ставке, без нового вопроса.
    sim._own_and_shared()
    assert len(_envelopes(sim, "round_ask")) == 1
    assert set(sim.deals) == {"C-OWN", "C-BACK"}


def test_answer_chain_decides_whether_the_single_trip_is_proposed(engine: WorldEngine) -> None:
    """Пара не собралась, но ставка экспедитора берётся одним рейсом: предлагать ли сделку, решает схема."""

    def run(document: dict[str, Any] | None) -> WorldSim:
        sim = _own_and_remembered(engine, document, back_rate=30_000)
        assert sim._own_and_shared() and len(_envelopes(sim, "round_ask")) == 1
        # Свой груз ушёл другой сделкой, пока ТК ждала ответ: круг уже не собрать.
        sim.cargos["C-OWN"].state = "delivered"
        _answered(sim)
        return sim

    proposed = run(None)
    assert [item["cargo_id"] for item in _envelopes(proposed, "propose_deal")] == ["C-BACK"]
    assert set(proposed.deals) == {"C-BACK"}
    document = default_document()
    _relink(document, "answer_pair", "no", "answer_gone")
    silent = run(document)
    assert _envelopes(silent, "propose_deal") == [] and silent.deals == {}
