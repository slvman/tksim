"""Схема ответа ТК на ставку экспедитора: проверка схемы и то, как её исполняет агент.

Встроенная схема повторяет прежний зашитый порядок шагов. Своя схема компании меняет
поведение этой ТК: числа блоков, порядок проверок, исходы.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from test_ask_price import _sim as _ask_sim
from test_booking_flow import _fill, _negotiation, _ready_offer, _sim, _texts
from test_phase1_sim import _cargo, _offer
from tksim.agents.rules import INSTANT_MARGIN_EXTRA, minimum_rate
from tksim.algorithm import (
    ASK,
    DEFAULT_ALGORITHM,
    VERSION,
    AlgoParams,
    Algorithm,
    AlgorithmError,
    default_document,
    parse_algorithm,
    upgrade_document,
)
from tksim.rates.provider import GapRateProvider
from tksim.scenario import CarrierTuning, with_company_algorithm
from tksim.sim.runner import WorldSim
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


def _use(engine: WorldEngine, carrier_id: str, document: dict[str, Any]) -> Algorithm:
    algorithm = parse_algorithm(document)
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
    assert stall is not None and stall.param("max_min") is None
    assert AlgoParams().tuning() == CarrierTuning().as_dict()
    for entry in ("price_request", "start", "window_closed", "proposal"):
        assert DEFAULT_ALGORITHM.entry(entry) is not None


def test_scheme_survives_json_round_trip_with_titles_and_flips() -> None:
    document = default_document()
    _node(document, "instant")["title"] = "  Берём   сразу?  "
    _node(document, "instant")["params"]["extra"] = 2.5
    _node(document, "wait")["params"] = {"min": 5, "max": 15}
    document["params"]["out_direction_margin"] = 14
    algorithm = parse_algorithm(document)
    again = parse_algorithm(algorithm.to_dict())
    assert again == algorithm
    instant = again.node("instant")
    assert instant is not None and instant.title == "Берём сразу?" and instant.param("extra") == 2.5
    assert again.params.out_direction_margin == 14
    rival = again.node("rival")
    assert rival is not None and rival.flip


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
        _relink(document, "passes", "no", "wait")
    elif name == "window_without_entry":
        document["nodes"] = [node for node in document["nodes"] if node["id"] != "closed"]
        document["edges"] = [edge for edge in document["edges"] if edge["from"] != "closed"]
    elif name == "ready_without_proposal":
        document["nodes"] = [node for node in document["nodes"] if node["id"] != "proposal"]
        document["edges"] = [edge for edge in document["edges"] if edge["from"] != "proposal"]
    elif name == "edge_into_entry":
        _relink(document, "instant", "no", "closed")
    elif name == "unknown_type":
        _node(document, "instant")["type"] = "coin_toss"
    elif name == "same_id":
        document["nodes"].append({"id": "quote", "type": "decline", "x": 0, "y": 0})
    elif name == "window_backwards":
        _node(document, "wait")["params"] = {"min": 30, "max": 10}
    elif name == "window_fraction":
        _node(document, "wait")["params"] = {"min": 2.5, "max": 10}
    elif name == "window_negative":
        _node(document, "wait")["params"] = {"min": -1, "max": 10}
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
        ("window_after_window", "«Ждать окно» стоит после окна ожидания"),
        ("window_without_entry", "нет входа «Окно ожидания закрылось»"),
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
    # ТК2 идёт по встроенной схеме: чужая правка её не трогает.
    assert sim._company("ТК2").flow is DEFAULT_ALGORITHM


def test_scheme_without_window_declines_instead_of_waiting(engine: WorldEngine) -> None:
    document = default_document()
    document["nodes"] = [node for node in document["nodes"] if node["id"] != "wait"]
    document["nodes"].append({"id": "no_wait", "type": "decline", "x": 320, "y": 280, "params": {"reason": "low_rate"}})
    _relink(document, "instant", "no", "no_wait")
    _use(engine, "ТК1", document)
    sim, cargo, threshold, instant = _threshold_case(engine)
    offer = _send(sim, cargo, "o-1", instant - 1)
    assert offer.state == "declined" and offer.reason == "low_rate"
    assert offer.counter_rate_rub == threshold
    assert _texts(sim, offer.conversation_id)[-1].startswith("Отказ: низкая ставка. Готов от")
    assert "ТК1" not in sim.boards


def test_window_length_comes_from_the_block_or_the_company(engine: WorldEngine) -> None:
    sim, cargo, threshold, _instant = _threshold_case(engine)
    now = engine.clock.now
    _send(sim, cargo, "o-1", threshold)
    assert now <= sim.boards["ТК1"].until <= now + timedelta(minutes=20)

    document = default_document()
    _node(document, "wait")["params"] = {"min": 7, "max": 7}
    _use(engine, "ТК2", document)
    far = _cargo(now, cargo_id="C-VLG", origin="vlg", dest="rnd", origin_city_id=4, dest_city_id=5)
    sim.add_cargo(far)
    rate = sim._min_rate("ТК2", far)
    assert rate is not None
    offer = _send(sim, far, "o-2", rate, carrier_id="ТК2")
    assert offer.state == "sent"
    assert sim.boards["ТК2"].until == now + timedelta(minutes=7)


def test_explicit_checks_name_the_reason(engine: WorldEngine) -> None:
    """Цепочка «есть машины → успевает → не удержана» с явными причинами вместо отказа «по ситуации»."""
    document = default_document()
    document["nodes"] += [
        {"id": "trucks", "type": "has_trucks", "x": 600, "y": 900},
        {"id": "time", "type": "on_time", "x": 600, "y": 1000},
        {"id": "held", "type": "not_held", "x": 600, "y": 1100},
        {"id": "d_none", "type": "decline", "x": 900, "y": 900, "params": {"reason": "no_truck"}},
        {"id": "d_late", "type": "decline", "x": 900, "y": 1000, "params": {"reason": "late"}},
        {"id": "d_busy", "type": "decline", "x": 900, "y": 1100, "params": {"reason": "truck_busy"}},
    ]
    _relink(document, "start", "next", "trucks")
    _relink(document, "trucks", "yes", "time")
    _relink(document, "trucks", "no", "d_none")
    _relink(document, "time", "yes", "held")
    _relink(document, "time", "no", "d_late")
    _relink(document, "held", "yes", "quote")
    _relink(document, "held", "no", "d_busy")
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
    document["edges"] = [edge for edge in document["edges"] if edge["to"] != "stall"]
    _relink(document, "rival", "yes", "confirm")
    _use(engine, "ТК1", document)
    sim, _rich, cheap, _a, b = _two_ready(engine)
    sim._carriers()
    assert b.state == "agreed" and b.stall_until is None and not sim.stalled
    sim._forwarders()
    assert sim.deals[cheap.cargo_id].truck_id == "ТК1-1"
    engine.audit()


def test_pause_length_comes_from_the_block(engine: WorldEngine) -> None:
    document = default_document()
    _node(document, "stall")["params"] = {"max_min": 12}
    _use(engine, "ТК1", document)
    sim, _rich, _cheap, _a, b = _two_ready(engine)
    sim._carriers()
    assert b.stall_until is not None
    assert (b.stall_until - engine.clock.now).total_seconds() == 12 * 60


def test_scheme_that_declines_a_contested_truck(engine: WorldEngine) -> None:
    document = default_document()
    document["nodes"].append(
        {"id": "busy", "type": "decline", "x": 940, "y": 640, "params": {"reason": "truck_busy"}}
    )
    document["nodes"] = [node for node in document["nodes"] if node["id"] != "stall"]
    document["edges"] = [edge for edge in document["edges"] if edge["to"] != "stall"]
    _relink(document, "rival", "yes", "busy")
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
    chain = [entry]
    for port in ("next", "yes", "yes", "no"):
        step = DEFAULT_ALGORITHM.follow(chain[-1], port)
        assert step is not None
        chain.append(step)
    assert [node.type for node in chain] == ["price_request", "on_time", "not_held", "poll_round_leg", "quote"]
    waiting = DEFAULT_ALGORITHM.follow(chain[3], "yes")
    assert waiting is not None and waiting.type == "await_leg"
    for check in chain[1:3]:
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
    old = _without_ask(default_document())
    old["version"] = 1
    old["nodes"].append({"id": "ask", "type": "has_trucks", "x": 900, "y": 900})
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION and len(old["nodes"]) + 8 == len(upgraded["nodes"])
    algorithm = parse_algorithm(upgraded)
    entry = algorithm.entry("price_request")
    # Занятый id не перетирается, цепочка встаёт слева от блоков схемы.
    assert entry is not None and entry.node_id == "ask_2" and entry.x == 40 - 560
    assert upgrade_document(upgraded) is upgraded
    # Версия 2 без входа — вход убрали намеренно.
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
