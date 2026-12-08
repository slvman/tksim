"""Поиск продолжения: машине без следующего рейса ТК сама ищет груз и называет свою ставку.

Раньше ТК искала обратный груз только сразу после брони рейса в город с ценностью ниже нуля
и только один раз. Машина, которая освободилась, ждала, пока экспедитор сам спросит ставку, —
а он помнил прежнюю, названную, когда ближайшая машина ТК стояла далеко.

Теперь у схемы ТК есть вход «Машина остаётся без рейса» с блоком «Искать продолжение».
ТК перебирает запомненные грузы, считает свою ставку для этой машины и, если та ниже уже
названной, спрашивает экспедитора: «Груз … ещё в силе? Какая ставка?».
Ставка экспедитора проходит порог машины — ТК берёт груз по ней. Не проходит — ТК называет
свою (блок «Назвать свою ставку»): «Готов везти груз … за X ₽». Экспедитор
запоминает X как встречную ТК (блок «Запомнить ставку ТК»): приемлема — называет ровно её
в ответе «в силе», без второго сообщения с тем же числом, и ТК предлагает сделку; выше
потолка повторной реплики нет — свою ставку экспедитор уже назвал, а «Готов везти» вопрос
не повторяет. Ставка ждёт роста цены груза.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from test_carrier_algorithm import _envelopes, _use
from test_exit_outlook import _back, _dialog, _flat, _provider
from tksim import forwarder_algorithm as forwarder_scheme
from tksim.algorithm import DEFAULT_ALGORITHM, VERSION, default_document, parse_algorithm, upgrade_document
from tksim.sim.runner import WorldSim
from tksim.sim.types import _money
from tksim.web.feed import _cargo_messages
from tksim.world.engine import Binding, WorldEngine

# Груз Казань → Москва, 830 км: себестоимость рейса ТК1 10 000 ₽, порожние 830 км — ещё 8 000 ₽.
# Из Москвы ТК1 называет 18 720 ₽: подача из дома и маржа рейса домой 4 п.
FAR_QUOTE = 18_720
# Та же ставка для машины, которая уже стоит в Казани: подгона нет. Маржа — рейс домой 4 п.
# и 3 п. за то, что последний рейс машины был не домой.
NEAR_RATE = 10_700


@pytest.fixture
def engine(scenario, tmp_path: Path) -> WorldEngine:
    """Мир без потока новых грузов: в прогоне на несколько часов есть только грузы теста."""
    quiet = replace(
        scenario, cargo=replace(scenario.cargo, carrier_per_day=0, forwarder_per_day=0, shared_per_day=0)
    )
    world = WorldEngine(quiet, seed=7, db_path=tmp_path / "sim.sqlite")
    yield world
    world.close()


def _world(engine: WorldEngine, document: dict[str, Any] | None = None, *, share: float = 0.0, below=()) -> WorldSim:
    """Эксп1 торгуется только с ТК1. Машины ТК1 стоят дома, в Москве. Учёт ценности города выключен:
    ставки здесь считаются только от себестоимости."""
    document = default_document() if document is None else document
    document["params"]["position_value_share_pct"] = share
    _use(engine, "ТК1", document)
    sim = WorldSim(engine, _provider(engine.scenario, below=below), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    return sim


def _quoted_from_afar(sim: WorldSim, price: float = 12_353) -> None:
    """Эксп1 спросил ставку на груз Казань → Москва. ТК1 назвала 18 720 ₽ — выше потолка, диалог закрыт."""
    sim.add_cargo(_back(sim.engine.clock.now, price_rub=price))
    sim._settle()
    assert [kind for kind, _text in _dialog(sim, "C-BACK")] == ["ask_price", "quote"]
    assert _dialog(sim, "C-BACK")[1] == ("quote", f"Готов от {_money(FAR_QUOTE)} ₽.")
    assert sim.deals == {} and _next_asks(sim) == []


def _next_asks(sim: WorldSim) -> list[dict[str, Any]]:
    """Вопросы поиска продолжения: и «какая ставка?», и «готов везти за X»."""
    return [ask for ask in _envelopes(sim, "round_ask") if ask.get("seek") == "next"]


def _named(sim: WorldSim) -> list[int]:
    """Ставки, которые ТК сама назвала в поиске продолжения."""
    return [ask["rate_rub"] for ask in _next_asks(sim) if "rate_rub" in ask]


def _move(sim: WorldSim, truck_id: str, city: str) -> None:
    """Машина освободилась в другом городе: рейс туда только что закончился."""
    truck = sim.engine.trucks[truck_id]
    now = sim.engine.clock.now
    truck.bindings.append(Binding("C-DONE", "msk", city, now - timedelta(hours=3), now))
    truck.city = city


# --- Схема ---


def test_builtin_scheme_searches_for_a_truck_without_a_next_trip() -> None:
    algorithm = DEFAULT_ALGORITHM
    entry = algorithm.entry("idle_truck")
    assert entry is not None and entry.block.title == "Машина остаётся без рейса"
    seek = algorithm.follow(entry, "next")
    assert seek is not None and seek.type == "seek_next" and seek.block.title == "Искать продолжение"
    # Ставка экспедитора порог не прошла — за сделкой одним рейсом стоит «Назвать свою ставку».
    solo = algorithm.node("answer_solo")
    assert solo is not None and solo.type == "propose_solo"
    name = algorithm.follow(solo, "next")
    assert name is not None and name.type == "name_rate" and name.block.title == "Назвать свою ставку"
    assert [spec.key for spec in seek.block.params] == ["limit", "pause", "ahead", "over", "step"]
    numbers = tuple(seek.param(key) for key in ("limit", "pause", "ahead", "over", "step"))
    assert numbers == (3, 60, 10.0, 25.0, 2.0)
    spots = [(node.x, node.y) for node in algorithm.nodes]
    assert all(
        abs(ax - bx) >= 240 or abs(ay - by) >= 90
        for index, (ax, ay) in enumerate(spots)
        for bx, by in spots[index + 1 :]
    )


def _without_idle(document: dict[str, Any], *, kinds: tuple[str, ...] = ("idle_truck", "seek_next")) -> dict[str, Any]:
    gone = {node["id"] for node in document["nodes"] if node["type"] in kinds}
    document["nodes"] = [node for node in document["nodes"] if node["id"] not in gone]
    document["edges"] = [edge for edge in document["edges"] if edge["from"] not in gone and edge["to"] not in gone]
    return document


def test_saved_scheme_before_the_search_gets_it_once() -> None:
    old = _without_idle(default_document(), kinds=("idle_truck", "seek_next", "name_rate"))
    old["version"] = 10
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION and len(upgraded["nodes"]) == len(old["nodes"]) + 3
    algorithm = parse_algorithm(upgraded)
    entry = algorithm.entry("idle_truck")
    assert entry is not None
    seek = algorithm.follow(entry, "next")
    assert seek is not None and seek.type == "seek_next"
    solo = next(node for node in algorithm.nodes if node.type == "propose_solo")
    name = algorithm.follow(solo, "next")
    assert name is not None and name.type == "name_rate"
    assert upgrade_document(upgraded) is upgraded
    # Файл нынешней версии без входа его не получает: поиск сняли намеренно.
    current = _without_idle(default_document())
    assert upgrade_document(current) is current
    assert parse_algorithm(current).entry("idle_truck") is None
    # То же с блоком «Назвать свою ставку»: выход сделки одним рейсом можно не подключать.
    bare = _without_idle(default_document(), kinds=("name_rate",))
    assert upgrade_document(bare) is bare
    solo = parse_algorithm(bare).node("answer_solo")
    assert solo is not None and parse_algorithm(bare).follow(solo, "next") is None


def test_forwarder_scheme_remembers_the_rate_the_carrier_names() -> None:
    algorithm = forwarder_scheme.DEFAULT_ALGORITHM
    offered = algorithm.node("asked_offered")
    assert offered is not None
    note = algorithm.follow(offered, "yes")
    assert note is not None and note.type == "fw_note_rate" and note.block.title == "Запомнить ставку ТК"
    after = algorithm.follow(note, "next")
    assert after is not None and after.type == "fw_rate_in_play"
    # Файл версии 1 получает блок при чтении, за тем же выходом «да».
    old = forwarder_scheme.default_document()
    old["nodes"] = [node for node in old["nodes"] if node["type"] != "fw_note_rate"]
    old["edges"] = [edge for edge in old["edges"] if edge["from"] != "asked_note"]
    for edge in old["edges"]:
        if edge["to"] == "asked_note":
            edge["to"] = "asked_play"
    old["version"] = 1
    forwarder_scheme.parse_algorithm(dict(old))
    upgraded = forwarder_scheme.upgrade_document(old)
    assert upgraded["version"] == forwarder_scheme.VERSION == 2
    assert len(upgraded["nodes"]) == len(old["nodes"]) + 1
    parsed = forwarder_scheme.parse_algorithm(upgraded)
    spliced = parsed.follow(parsed.node("asked_offered"), "yes")  # type: ignore[arg-type]
    assert spliced is not None and spliced.type == "fw_note_rate"
    assert parsed.follow(spliced, "next") == parsed.node("asked_play")
    assert forwarder_scheme.upgrade_document(upgraded) is upgraded
    # Нынешняя версия без блока — его убрали намеренно.
    current = dict(old, version=forwarder_scheme.VERSION)
    assert forwarder_scheme.upgrade_document(current) is current


# --- Свободная машина ---


def test_freed_truck_takes_the_cargo_at_the_forwarder_rate(engine: WorldEngine) -> None:
    """Экспедитор помнит 18 720 ₽. Машина освободилась в Казани: ставка экспедитора 11 050 ₽ ей подходит."""
    sim = _world(engine)
    _quoted_from_afar(sim, price=13_000)
    _move(sim, "ТК1-1", "kzn")
    sim._settle()
    asks = _next_asks(sim)
    assert len(asks) == 1
    ask = asks[0]
    assert (ask["cargo_id"], ask["from_city"]) == ("C-BACK", "kzn")
    assert "rate_rub" not in ask and "with_cargo_id" not in ask
    # Свою ставку ТК не называет: ставка экспедитора 13 000 × (1 − 15 %) выше её 10 700 ₽.
    assert _dialog(sim, "C-BACK")[2:] == [
        ("round_ask", "Груз C-BACK ещё в силе? Какая ставка?"),
        ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(11_050)} ₽."),
        ("propose_deal", f"Предлагаю заключить сделку по ставке {_money(11_050)} ₽."),
        ("deal_confirm", "Подтверждаю перевозку."),
        ("scheduled", f"Рейс назначен, сделка {sim.deals['C-BACK'].deal_id}."),
    ]
    deal = sim.deals["C-BACK"]
    assert deal.truck_id == "ТК1-1" and deal.carrier_rate_rub == 11_050
    assert sim.plans["C-BACK"].deadhead_km == 0
    assert sim.carrier._pending == {} and _named(sim) == []
    titles = [row["card_title"] for row in _cargo_messages(sim, "C-BACK")]
    assert "ТК1 → Эксп1: Ещё в силе? Какая ставка?" in titles


def test_freed_truck_names_its_own_rate_when_the_forwarder_rate_is_short(engine: WorldEngine) -> None:
    """Ставка экспедитора 10 500 ₽ ниже порога машины 10 700 ₽: ТК называет свою, и экспедитор её берёт."""
    sim = _world(engine)
    _quoted_from_afar(sim)
    _move(sim, "ТК1-1", "kzn")
    sim._settle()
    assert _named(sim) == [NEAR_RATE]
    assert _dialog(sim, "C-BACK")[2:] == [
        ("round_ask", "Груз C-BACK ещё в силе? Какая ставка?"),
        ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(10_500)} ₽."),
        ("round_ask", f"Готов везти груз C-BACK за {_money(NEAR_RATE)} ₽."),
        ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(NEAR_RATE)} ₽."),
        # Ставка уже названа в ответе «в силе»: «Моя ставка» с тем же числом не уходит.
        ("propose_deal", f"Предлагаю заключить сделку по ставке {_money(NEAR_RATE)} ₽."),
        ("deal_confirm", "Подтверждаю перевозку."),
        ("scheduled", f"Рейс назначен, сделка {sim.deals['C-BACK'].deal_id}."),
    ]
    deal = sim.deals["C-BACK"]
    assert deal.truck_id == "ТК1-1" and deal.carrier_rate_rub == NEAR_RATE
    assert sim.plans["C-BACK"].deadhead_km == 0
    assert sim.carrier._pending == {} and sim.carrier._return_dialogs == {}
    # В журнале карточки ставка ТК видна в её вопросе.
    titles = [row["card_title"] for row in _cargo_messages(sim, "C-BACK")]
    assert f"ТК1 → Эксп1: Готов везти за {_money(NEAR_RATE)} ₽." in titles


@pytest.mark.parametrize("pause_over", [False, True])
def test_round_that_dropped_the_carrier_does_not_repeat_the_named_rate(
    engine: WorldEngine, pause_over: bool
) -> None:
    """Раунд уже снял предложение ТК, а ответ «в силе» только что назвал её ставку.

    Так в диалоге local-20101: ``next:…:own`` назвал 101 976 ₽, следом ушёл offer
    «Новая ставка 101 976 (было 109 032)» — в диалоге уже была другая ставка экспедитора.
    Сделку по этому ответу предлагает ТК. Пауза ещё идёт — ответ шёл бы отдельным раундом
    на встречную; пауза вышла — новым раундом, где у ТК в очереди ровно её ставка.
    Опрос ``rate:`` этот запрет не включает.
    """
    sim = _world(engine)
    _quoted_from_afar(sim)
    _move(sim, "ТК1-1", "kzn")
    sim._carriers()
    sim._forwarders()
    sim._carriers()
    negotiation = sim.negotiations["C-BACK"]
    # Пустой раунд утра снял offered: встречная была выше потолка и в раунд не попала.
    negotiation.offered.clear()
    if pause_over:
        negotiation.next_round_at = sim.engine.clock.now
    conversation = sim.bus.find("Эксп1", "ТК1", "C-BACK")
    assert conversation is not None
    cargo = sim.cargos["C-BACK"]
    prior = sim._post_message(
        conversation_id=conversation.conversation_id,
        sender="Эксп1",
        recipient="ТК1",
        text=f"Моя ставка {_money(9_000)} ₽.",
        envelope={
            "run": sim.engine.run_id,
            "type": "offer",
            "offer_id": "prior-offer",
            "cargo_id": cargo.cargo_id,
            "forwarder_id": "Эксп1",
            "from": cargo.origin,
            "to": cargo.dest,
            "weight_t": cargo.weight_t,
            "rate_rub": 9_000,
            "round": 1,
        },
    )
    sim.seen.add(prior.message_id)
    sim.bus.ack(prior.message_id)

    sim._forwarders()
    sim._carriers()
    sim._forwarders()

    dialog = _dialog(sim, "C-BACK")
    answer = f"Да, груз C-BACK в силе, ставка {_money(NEAR_RATE)} ₽."
    index = next(i for i, (kind, text) in enumerate(dialog) if kind == "round_answer" and text == answer)
    assert [kind for kind, _text in dialog[index + 1 :]] == ["propose_deal", "deal_confirm", "scheduled"]
    assert not any("Новая ставка" in text for _kind, text in dialog)
    assert dialog[index + 1] == ("propose_deal", f"Предлагаю заключить сделку по ставке {_money(NEAR_RATE)} ₽.")
    deal = sim.deals["C-BACK"]
    assert deal.truck_id == "ТК1-1" and deal.carrier_rate_rub == NEAR_RATE


def test_rate_above_the_forwarder_ceiling_waits_for_the_price(engine: WorldEngine) -> None:
    """Потолок экспедитора 9 900 ₽ ниже ставки ТК: сделки нет, но ставка запомнена и сработает с ростом цены."""
    sim = _world(engine)
    _quoted_from_afar(sim, price=11_000)
    _move(sim, "ТК1-1", "kzn")
    sim._settle()
    assert _named(sim) == [NEAR_RATE]
    # «Готов везти» — не новый вопрос. Ставку 9 350 ₽ экспедитор уже назвал, второй раз она не уходит.
    assert _dialog(sim, "C-BACK")[2:] == [
        ("round_ask", "Груз C-BACK ещё в силе? Какая ставка?"),
        ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(9_350)} ₽."),
        ("round_ask", f"Готов везти груз C-BACK за {_money(NEAR_RATE)} ₽."),
    ]
    assert sim.deals == {}
    negotiation = sim.negotiations["C-BACK"]
    assert negotiation.counters["ТК1"] == NEAR_RATE
    # Диалог, который ТК открыла вопросом, слот не занимает.
    conversation = sim.bus.find("Эксп1", "ТК1", "C-BACK")
    assert conversation is not None and not conversation.open
    assert sim.carrier._pending == {}
    # Цена груза выросла: потолок 10 800 ₽ покрыл ставку ТК, экспедитор сам шлёт её ставкой.
    sim.cargos["C-BACK"].price_rub = 12_000.0
    sim.run_until(engine.clock.now + timedelta(hours=3))
    deal = sim.deals["C-BACK"]
    assert deal.carrier_rate_rub == NEAR_RATE and deal.truck_id == "ТК1-1"


def test_own_rate_without_a_new_question_does_not_repeat_the_named_rate(engine: WorldEngine) -> None:
    """Так в диалоге local-813: после ответа на ``next:`` ушло «Готов везти», и та же ставка повторилась.

    Сообщение 12 уже назвало 125 435 ₽. Сообщение 13 — своя ставка ТК, не вопрос «ещё в силе?».
    Сообщение 14 с тем же числом уходить не должно: нового вопроса не было. ``offer`` с этой суммой
    тоже нет. Настоящий вопрос «ещё в силе?» ответ получает. Опрос ``rate:`` запрет не включает.
    """
    sim = _world(engine)
    _quoted_from_afar(sim, price=11_000)
    _move(sim, "ТК1-1", "kzn")
    sim._settle()
    rate = _money(9_350)
    dialog = _dialog(sim, "C-BACK")
    assert dialog[2:] == [
        ("round_ask", "Груз C-BACK ещё в силе? Какая ставка?"),
        ("round_answer", f"Да, груз C-BACK в силе, ставка {rate} ₽."),
        ("round_ask", f"Готов везти груз C-BACK за {_money(NEAR_RATE)} ₽."),
    ]
    assert not any(kind == "offer" for kind, _text in dialog)
    own = _next_asks(sim)[-1]
    assert str(own["round_id"]).endswith(":own") and own["rate_rub"] == NEAR_RATE
    assert not any(
        (message.envelope or {}).get("round_id") == own["round_id"]
        for message in sim.bus.messages.values()
        if (message.envelope or {}).get("type") == "round_answer"
    )
    conversation = sim.bus.find("Эксп1", "ТК1", "C-BACK")
    assert conversation is not None and not conversation.open
    assert sim.carrier._pending == {} and sim.negotiations["C-BACK"].counters["ТК1"] == NEAR_RATE

    # Новый вопрос без ставки — не повтор «Готов везти»: ту же сумму экспедитор называет снова.
    offer = sim.offers[sim.carrier.memory["ТК1"]["C-BACK"].offer_id]
    reopened = sim.carrier._reopen(offer)
    assert reopened is not None
    sim._post_message(
        conversation_id=reopened,
        sender="ТК1",
        recipient="Эксп1",
        text="Груз C-BACK ещё в силе? Какая ставка?",
        envelope={
            "run": sim.engine.run_id,
            "type": "round_ask",
            "round_id": "next:ТК1:ТК1-1:C-BACK:again",
            "offer_id": offer.offer_id,
            "cargo_id": "C-BACK",
            "seek": "next",
        },
    )
    assert sim._forwarder_inbox("Эксп1")
    assert _dialog(sim, "C-BACK")[-1] == ("round_answer", f"Да, груз C-BACK в силе, ставка {rate} ₽.")


def test_rate_just_learned_is_not_asked_again_for_another_truck(engine: WorldEngine) -> None:
    """Цену только что назвали одной машине: другая в этом проходе «какая ставка?» не пишет.

    Порог повтора вторую машину не держит — её ставка заметно ниже уже названной. Держит только
    метка прохода. Следующий поиск, когда метка снята, вопрос уходит.
    """
    sim = _world(engine)
    _quoted_from_afar(sim, price=11_000)
    _move(sim, "ТК1-1", "kzn")
    sim._settle()
    assert ("ТК1", "C-BACK") in sim.carrier._rate_just_heard
    asked = len(_next_asks(sim))
    assert asked == 2 and _named(sim) == [NEAR_RATE]
    _move(sim, "ТК1-2", "kzn")
    # Названная своей ставка первой машины вторую не закрывает: порог повтора её бы пропустил.
    sim.carrier._named[("ТК1", "C-BACK")] = FAR_QUOTE
    sim.carrier._next_search.pop("ТК1-2", None)
    assert not sim.carrier._seek_next("ТК1")
    assert len(_next_asks(sim)) == asked
    sim.carrier._rate_just_heard.clear()
    sim.carrier._next_search.pop("ТК1-2", None)
    assert sim.carrier._seek_next("ТК1")
    asks = _next_asks(sim)
    assert len(asks) == asked + 1
    repeat = asks[-1]
    assert repeat["round_id"].startswith("next:ТК1:ТК1-2:")
    assert "rate_rub" not in repeat


def test_search_does_not_repeat_a_rate_the_forwarder_already_knows(engine: WorldEngine) -> None:
    """Ставка для машины не стала ниже названной — повторного вопроса нет, сколько бы поисков ни прошло."""
    sim = _world(engine)
    _quoted_from_afar(sim, price=11_000)
    # Все машины дома: их ставка та же, что уже названа в ответе на запрос цены.
    sim.run_until(engine.clock.now + timedelta(hours=2))
    assert _next_asks(sim) == []
    _move(sim, "ТК1-1", "kzn")
    sim._settle()
    assert _named(sim) == [NEAR_RATE] and len(_next_asks(sim)) == 2
    # Пауза между поисками вышла. Простой снизил маржу машины на полпункта — меньше порога
    # повтора (2 %): с такой ставкой экспедитор, считай, знаком, вопроса нет.
    sim.run_until(engine.clock.now + timedelta(minutes=90))
    assert len(_next_asks(sim)) == 2
    # Простой снизил маржу машины больше чем на два пункта: ТК снова спрашивает и называет новую ставку.
    sim.run_until(engine.clock.now + timedelta(hours=6))
    rates = _named(sim)
    assert len(rates) == 2 and rates[1] <= NEAR_RATE * 0.98 and len(_next_asks(sim)) == 4
    assert sim.negotiations["C-BACK"].counters["ТК1"] == rates[1]


def test_rate_far_above_the_market_is_not_offered(engine: WorldEngine) -> None:
    """Средняя ATI Казань → Москва 8 000 ₽: ставка 10 700 ₽ выше неё больше чем на 25 % — ТК не пишет."""
    sim = _world(engine, below=("kzn",))
    _quoted_from_afar(sim)
    _move(sim, "ТК1-1", "kzn")
    sim._settle()
    assert sim._lane_average("kzn", "msk") == 8_000
    assert _next_asks(sim) == [] and sim.deals == {}
    # Число блока шире — вопрос уходит.
    document = default_document()
    next(node for node in document["nodes"] if node["type"] == "seek_next")["params"] = {"over": 40}
    document["params"]["position_value_share_pct"] = 0.0
    _use(engine, "ТК1", document)
    sim.carrier._next_search.clear()
    sim._settle()
    assert len(_next_asks(sim)) >= 1 and _next_asks(sim)[0]["cargo_id"] == "C-BACK"


def test_empty_haul_limit_cuts_only_the_carriers_own_search(engine: WorldEngine) -> None:
    """Предел километров — только свой поиск. Входящий запрос экспедитора дальнюю подачу не теряет."""
    document = default_document()
    document["params"]["search_empty_km"] = 100
    document["params"]["position_value_share_pct"] = 0.0
    sim = _world(engine, document)
    # Запрос экспедитора при машине в Москве: подгон 830 км, ставка всё равно названа.
    _quoted_from_afar(sim)
    # Свой поиск ту же дальнюю подачу не спрашивает, хотя названная ставка уже не держит повтор.
    sim.carrier._rate_just_heard.clear()
    sim.carrier._named[("ТК1", "C-BACK")] = 10**9
    sim.carrier._next_search.clear()
    assert not sim.carrier._seek_next("ТК1")
    assert _next_asks(sim) == []
    # Машина уже в городе погрузки: подгона нет, предел вопрос не держит.
    _move(sim, "ТК1-1", "kzn")
    sim.carrier._next_search.clear()
    assert sim.carrier._seek_next("ТК1")
    assert [ask["cargo_id"] for ask in _next_asks(sim)] == ["C-BACK"]


def test_scheme_without_the_entry_does_not_search(engine: WorldEngine) -> None:
    sim = _world(engine, _without_idle(default_document()))
    _quoted_from_afar(sim)
    _move(sim, "ТК1-1", "kzn")
    sim.run_until(engine.clock.now + timedelta(hours=2))
    assert _next_asks(sim) == [] and sim.deals == {}


def test_own_and_shared_cargo_and_live_polls_are_not_asked(engine: WorldEngine) -> None:
    sim = _world(engine)
    _quoted_from_afar(sim)
    _move(sim, "ТК1-1", "kzn")
    # По грузу идёт живой опрос этой ТК: он уже в торге.
    offer = sim.offers[sim.carrier.memory["ТК1"]["C-BACK"].offer_id]
    offer.state = "sent"
    sim.carrier._seek_next("ТК1")
    assert _next_asks(sim) == []
    # Груз уже забрали.
    offer.state = "quoted"
    sim.cargos["C-BACK"].state = "assigned"
    sim.carrier._next_search.clear()
    sim.carrier._seek_next("ТК1")
    assert _next_asks(sim) == []


# --- Машина в рейсе ---


def test_search_starts_before_the_last_trip_ends(engine: WorldEngine) -> None:
    """Рейс в Казань назначен. За 10 рабочих часов до его конца ТК ищет машине следующий груз."""
    sim = _world(engine)
    _quoted_from_afar(sim)
    own = _flat(engine.clock.now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",), price_rub=12_000)
    sim.add_cargo(own)
    sim._settle()
    trip = sim.deals["C-OWN"]
    truck = engine.trucks[trip.truck_id]
    plan = sim.plans["C-OWN"]
    # До конца рейса больше десяти рабочих часов: искать рано.
    assert sim._elapsed(engine.clock.now, plan.unload_end) > 10 * 3600
    assert not sim.carrier._awaits_work(truck, 10 * 3600)
    assert _next_asks(sim) == []
    sim.run_until(sim._later(plan.unload_end, -0))
    asks = _next_asks(sim)
    assert asks and asks[0]["cargo_id"] == "C-BACK"
    # Вопрос ушёл до конца рейса: машина ещё везла груз в Казань, а встанет под новый уже там.
    first = next(
        message
        for message in sorted(sim.bus.messages.values(), key=lambda item: item.seq)
        if (message.envelope or {}).get("seek") == "next"
    )
    assert first.sim_at is not None and first.sim_at < plan.unload_end
    assert sim._elapsed(first.sim_at, plan.unload_end) <= 10 * 3600
    assert asks[0]["with_cargo_id"] == "C-OWN" and asks[0]["from_city"] == "kzn"
    back = sim.deals["C-BACK"]
    assert back.truck_id == trip.truck_id and sim.plans["C-BACK"].deadhead_km == 0
    assert sim.plans["C-BACK"].load_start >= plan.unload_end


def test_truck_with_a_full_schedule_does_not_search(engine: WorldEngine) -> None:
    """Два незаконченных рейса — круг: третьего пока не назначить. Кончился первый — второй ищет продолжение."""
    sim = _world(engine)
    truck = engine.trucks["ТК1-1"]
    now = engine.clock.now
    truck.bindings.append(Binding("C-A", "msk", "kzn", now, now + timedelta(hours=30)))
    truck.bindings.append(Binding("C-B", "kzn", "msk", now + timedelta(hours=30), now + timedelta(hours=60)))
    assert not sim.carrier._awaits_work(truck, 1_000 * 3600)
    # Остался последний рейс круга: его конец в пределах срока — машине ищут следующий.
    truck.bindings[0] = Binding("C-A", "msk", "kzn", now - timedelta(hours=2), now - timedelta(hours=1))
    assert sim.carrier._awaits_work(truck, 1_000 * 3600)
    assert not sim.carrier._awaits_work(truck, 3600)
    # Свободная машина ищет всегда.
    assert sim.carrier._awaits_work(engine.trucks["ТК1-2"], 0)


def test_cargo_any_forwarder_rate_suits_is_still_asked(engine: WorldEngine) -> None:
    """Поправка на ценность города покрыла себестоимость с маржой: машине подходит любая ставка.

    Казань — тупик, доля учёта 1000 %: порог рейса Казань → Москва для машины в Казани ниже нуля.
    Такой груз не выпадает из поиска: ТК спрашивает ставку экспедитора и берёт груз по ней.
    """
    sim = _world(engine, share=1_000, below=("kzn",))
    _quoted_from_afar(sim)
    _move(sim, "ТК1-1", "kzn")
    truck = engine.trucks["ТК1-1"]
    cargo = sim.cargos["C-BACK"]
    assert sim.carrier._shift("ТК1", "kzn", "msk") > sim._trip_cost(cargo, "ТК1", 0) * 2
    assert sim.carrier._decide("ТК1", cargo, 1)[0] is None
    sim._settle()
    asks = _next_asks(sim)
    assert len(asks) == 1 and "rate_rub" not in asks[0]
    assert _dialog(sim, "C-BACK")[2:] == [
        ("round_ask", "Груз C-BACK ещё в силе? Какая ставка?"),
        ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(10_500)} ₽."),
        ("propose_deal", f"Предлагаю заключить сделку по ставке {_money(10_500)} ₽."),
        ("deal_confirm", "Подтверждаю перевозку."),
        ("scheduled", f"Рейс назначен, сделка {sim.deals['C-BACK'].deal_id}."),
    ]
    assert sim.deals["C-BACK"].truck_id == truck.truck_id and sim.deals["C-BACK"].carrier_rate_rub == 10_500
    # Своей ставки у такого вопроса нет: называть ниже нуля нечего.
    assert _named(sim) == []


def test_cargo_asked_without_an_own_rate_is_not_asked_again(engine: WorldEngine) -> None:
    """Любая ставка подходит, но сделки не вышло: второй раз о том же грузе ТК не пишет."""
    sim = _world(engine, share=1_000, below=("kzn",))
    _quoted_from_afar(sim)
    _move(sim, "ТК1-1", "kzn")
    # Экспедитор на вопрос не ответит: диалоги экспедитора в этом проходе не читаются.
    assert sim.carrier._seek_next("ТК1")
    assert len(_next_asks(sim)) == 1 and sim.carrier._named[("ТК1", "C-BACK")] == 0
    sim.carrier._pending.clear()
    sim.carrier._next_search.clear()
    assert not sim.carrier._seek_next("ТК1")
    assert len(_next_asks(sim)) == 1


def test_next_search_is_an_event_of_the_run(engine: WorldEngine) -> None:
    """Пауза между поисками вышла — прогон просыпается сам, даже если других событий нет."""
    document = default_document()
    next(node for node in document["nodes"] if node["type"] == "seek_next")["params"] = {"pause": 5, "step": 0}
    sim = _world(engine, document)
    _quoted_from_afar(sim, price=11_000)
    _move(sim, "ТК1-1", "kzn")
    start = engine.clock.now
    sim._settle()
    # Первый поиск: вопрос и своя ставка, выше потолка экспедитора. Сделки нет.
    assert len(_next_asks(sim)) == 2 and sim.deals == {}
    assert sim.carrier._next_search["ТК1-1"] == start + timedelta(minutes=5)
    # Грузов, цен и переговоров в эти минуты нет: следующий поиск — единственное событие.
    sim._dirty = False
    assert sim._next_time() == start + timedelta(minutes=5)
    sim.run_until(start + timedelta(minutes=6))
    asks = [
        message
        for message in sorted(sim.bus.messages.values(), key=lambda item: item.seq)
        if (message.envelope or {}).get("seek") == "next"
    ]
    # Через пять минут ТК спросила снова: простой чуть снизил её ставку, порог повтора здесь ноль.
    assert len(asks) == 4
    assert [message.sim_at for message in asks[2:]] == [start + timedelta(minutes=5)] * 2
    assert _named(sim)[1] < _named(sim)[0]
    assert sim.carrier._next_search["ТК1-1"] == start + timedelta(minutes=10)


def test_start_of_the_search_window_is_an_event_of_the_run(engine: WorldEngine) -> None:
    """Все машины в рейсе, других событий нет: прогон сам просыпается за час до конца рейса и ищет."""
    document = default_document()
    next(node for node in document["nodes"] if node["type"] == "seek_next")["params"] = {"ahead": 1}
    sim = _world(engine, document)
    _quoted_from_afar(sim)
    now = engine.clock.now
    done = now + timedelta(hours=5)
    for truck in sim._company_trucks("ТК1"):
        dest = "kzn" if truck.truck_id == "ТК1-1" else "msk"
        truck.bindings.append(Binding(f"C-{truck.truck_id}", "msk", dest, now, done))
        truck.cargo_id = f"C-{truck.truck_id}"
        truck.state = "in_transit"
        truck.parked = False
    sim._settle()
    assert _next_asks(sim) == []
    # Начало окна поиска запланировано: за час рабочего времени до конца рейса.
    opens = done - timedelta(hours=1)
    assert sim.carrier._search_opens["ТК1-1"] == opens
    planned = sorted(key for when, _seq, kind, key in sim._agenda if kind == "seek" and when == opens)
    assert planned == [f"ТК1-{index}" for index in range(1, 6)]
    # Ни одно другое событие прогона на этот момент не приходится.
    sim.run_until(opens - timedelta(minutes=1))
    assert _next_asks(sim) == []
    sim._dirty = False
    assert sim._next_time() == opens
    sim.run_until(opens + timedelta(minutes=1))
    first = next(
        message
        for message in sorted(sim.bus.messages.values(), key=lambda item: item.seq)
        if (message.envelope or {}).get("seek") == "next"
    )
    assert first.sim_at == opens and first.envelope["with_cargo_id"] == "C-ТК1-1"
    assert first.envelope["from_city"] == "kzn" and first.envelope["cargo_id"] == "C-BACK"
    # Сделка есть ещё до конца рейса: груз встанет сразу за ним.
    assert sim.deals["C-BACK"].truck_id == "ТК1-1"
