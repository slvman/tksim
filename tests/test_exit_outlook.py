"""Выезд из города выгрузки по средним ставкам ATI и поиск обратного груза для круга.

Прежде чем согласиться на прямой рейс, ТК смотрит, по какой ставке и с каким доходом машина
уедет из города выгрузки. Ставки оттуда ниже себестоимости — ТК сразу ищет обратный груз:
как только рейс назначен, пишет экспедиторам запомненных грузов из этого города. Экспедитор
называет ставку на этот момент, и если она подходит, ТК сама предлагает сделку.

Надбавка за выезд (число схемы, по умолчанию 0): доля убытка выезда входит в порог и ставку
прямого рейса в такой город, а следующий рейс за ним может быть ниже своей себестоимости
на эту надбавку — если сам ведёт в город, откуда выезд окупается.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import LOGIC_RUB_PER_KM
from test_carrier_algorithm import _envelopes, _relink, _use, _without_initiative
from test_phase1_sim import _cargo
from tksim.agents.carrier import RETURN_ASK_LIMIT
from tksim.agents.daily import scheme_outline
from tksim.agents.rules import ExitOutlook, exit_outlook, exit_surcharge_rub
from tksim.algorithm import (
    DEFAULT_ALGORITHM,
    MAX_NODES,
    VERSION,
    AlgorithmError,
    default_document,
    parse_algorithm,
    upgrade_document,
)
from tksim.bus.envelope import PREFIX
from tksim.cargo.ladder import Ladder
from tksim.money import rubles
from tksim.rates.provider import FixtureRateProvider, GapRateProvider
from tksim.rates.snapshot import SnapshotRateProvider
from tksim.scenario import Scenario, load_scenario
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.sim.types import Offer, _money
from tksim.web.feed import _cargo_messages
from tksim.world.engine import WorldEngine

SNAPSHOT = Path(__file__).parents[1] / "data" / "average_prices_2026-11-01.json"
# Москва → Казань и обратно стоит ТК по 10 000 ₽. Порожние 830 км — ещё 8 000 ₽.
# Из Москвы за грузом Казань → Москва ТК1 готова от 18 720 ₽: подача из дома, маржа 4 п.
FAR_QUOTE = 18_720
# Свой груз ТК1 Москва → Казань за 12 000 ₽: прибыль 2 000 ₽, прибавка второго плеча — от 400 ₽.
OWN_PRICE = 12_000
# Цена обратного груза у заказчика. Ставка раунда экспедитора — цена × (1 − 15 %) = 10 500 ₽:
# ниже порога одного рейса (10 700 ₽), но круг со взятым рейсом держит.
BACK_PRICE = 12_353
BACK_RATE = 10_500


def _provider(scenario: Scenario, *, below: tuple[str, ...] = ("kzn",)) -> FixtureRateProvider:
    """Средние ATI по всем направлениям: из городов ``below`` — 80 % себестоимости, из остальных — 150 %."""
    lanes = []
    for origin in scenario.cities:
        for dest in scenario.cities:
            if origin.sim_code == dest.sim_code:
                continue
            km = scenario.lane(origin.sim_code, dest.sim_code).km
            per_km = LOGIC_RUB_PER_KM * (0.8 if origin.sim_code in below else 1.5)
            lanes.append(
                {
                    "from_city_id": origin.city_id,
                    "to_city_id": dest.city_id,
                    "average_rub_per_km": per_km,
                    # Разброс у всех направлений один: маржа экспедитора стартует ровно с 15 %.
                    "upper_rub_per_km": 30,
                    "bottom_rub_per_km": 5,
                    "average_rub": rubles(per_km * km),
                    "distance_km": km,
                }
            )
    return FixtureRateProvider(
        {"demo": True, "source": "average_prices", "vat_basis": "without_vat", "body_type": "tent", "lanes": lanes}
    )


def _flat(now, **fields: Any):
    price = float(fields.pop("price_rub", 10_000))
    ladder = Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price)
    return _cargo(now, price_rub=price, ladder=ladder, **fields)


def _back(now, **fields: Any):
    """Груз экспедитора из Казани в Москву: обратный для рейса Москва → Казань."""
    fields.setdefault("cargo_id", "C-BACK")
    return _flat(now, origin="kzn", dest="msk", origin_city_id=80, dest_city_id=3611, **fields)


def _human(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.startswith(PREFIX))


def _dialog(sim: WorldSim, cargo_id: str, carrier_id: str = "ТК1") -> list[tuple[str, str]]:
    """Реплики диалога Эксп1 с ТК по грузу: тип и текст."""
    conversation = sim.bus.find("Эксп1", carrier_id, cargo_id)
    assert conversation is not None
    return [
        (message.envelope["type"], _human(message.text))
        for message in sim.bus.messages_in(conversation.conversation_id)
        if message.envelope
    ]


def _seeks(sim: WorldSim) -> list[dict[str, Any]]:
    return [ask for ask in _envelopes(sim, "round_ask") if ask.get("seek") == "return"]


# --- Оценка выезда ---


def test_exit_outlook_weighs_lanes_by_cargo_flow() -> None:
    """Частое направление весит больше редкого: ставка, себестоимость и доход — средневзвешенные."""
    outlook = exit_outlook([(3, 100_000, 80_000), (1, 40_000, 80_000)])
    assert outlook == ExitOutlook(rate_rub=85_000, cost_rub=80_000, lanes=2)
    assert outlook.profit_rub == 5_000 and not outlook.below_cost
    # Те же направления, но частое — убыточное: ставки из города ниже себестоимости.
    reverse = exit_outlook([(1, 100_000, 80_000), (3, 40_000, 80_000)])
    assert reverse is not None and reverse.rate_rub == 55_000
    assert reverse.profit_rub == -25_000 and reverse.below_cost


def test_exit_outlook_without_lanes_or_weights() -> None:
    # Направлений нет — оценки нет.
    assert exit_outlook([]) is None
    # Направление без грузов в оценку не входит, пока вес есть хоть у одного.
    only = exit_outlook([(0, 10, 100), (2, 120, 100)])
    assert only == ExitOutlook(rate_rub=120, cost_rub=100, lanes=1)
    # Веса нет ни у одного — все направления поровну.
    even = exit_outlook([(0, 80, 100), (0, 120, 100)])
    assert even == ExitOutlook(rate_rub=100, cost_rub=100, lanes=2)
    # Ровно себестоимость — ещё не ниже.
    assert even.profit_rub == 0 and not even.below_cost


def test_world_reads_the_exit_from_ati_averages_and_cargo_flow(engine: WorldEngine) -> None:
    sim = WorldSim(engine, _provider(engine.scenario), seed=3)
    scenario = engine.scenario
    kazan = sim._exit_outlook("ТК1", "kzn")
    assert kazan is not None and kazan.lanes == 8 and kazan.below_cost
    # Вес — число грузов по направлению из той же статистики, по которой генератор выбирает направление.
    weights = {city.sim_code: sim.generator.directions.weight("kzn", city.sim_code) for city in scenario.cities}
    total = sum(weights.values())
    cost = sum(
        weight * rubles(LOGIC_RUB_PER_KM * scenario.lane("kzn", dest).km)
        for dest, weight in weights.items()
        if weight
    )
    assert kazan.cost_rub == rubles(cost / total)
    assert kazan.rate_rub < kazan.cost_rub and kazan.profit_rub == kazan.rate_rub - kazan.cost_rub
    moscow = sim._exit_outlook("ТК1", "msk")
    assert moscow is not None and not moscow.below_cost and moscow.profit_rub > 0
    # У экспедитора ₽/км нет: оценивать нечем.
    assert sim._exit_outlook("Эксп1", "kzn") is None


def test_exit_without_ati_averages_has_no_estimate(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    assert sim._exit_outlook("ТК1", "kzn") is None
    # Сказать, что ставки ниже себестоимости, нечем: проверка схемы отвечает «да».
    cargo = _flat(engine.clock.now)
    assert sim.carrier._exit_pays("ТК1", cargo)


def test_committed_snapshot_marks_the_cities_trucks_get_stuck_in(tmp_path: Path) -> None:
    """Снимок ATI 2026-11-01 и ₽/км сценария: выезд ниже себестоимости из Самары, Ростова и Краснодара."""
    scenario = load_scenario()
    world = WorldEngine(scenario, seed=7, db_path=tmp_path / "sim.sqlite")
    try:
        sim = WorldSim(world, SnapshotRateProvider.from_path(SNAPSHOT), seed=7)
        for carrier in ("ТК1", "ТК2", "ТК3"):
            losing = set()
            for city in scenario.cities:
                outlook = sim._exit_outlook(carrier, city.sim_code)
                assert outlook is not None and outlook.lanes == 8
                if outlook.below_cost:
                    losing.add(city.sim_code)
            assert losing == {"sam", "rnd", "krd"}
    finally:
        world.close()


# --- Схема ---


def test_builtin_scheme_checks_the_exit_before_agreeing() -> None:
    """Выезд из города выгрузки — перед согласием на прямой рейс: чужой груз и свой."""
    algorithm = DEFAULT_ALGORITHM
    for before, port, agree in (("after", "yes", "confirm"), ("own_ask", "no", "own_trip")):
        source = algorithm.node(before)
        assert source is not None
        check = algorithm.follow(source, port)
        assert check is not None and check.type == "exit_pays" and not check.params
        direct = algorithm.follow(check, "yes")
        assert direct is not None and direct.type == agree
        seek = algorithm.follow(check, "no")
        assert seek is not None and seek.type == "seek_return" and not seek.params
        # Поиск согласие не задерживает: за ним тот же исход.
        assert algorithm.follow(seek, "next") == direct
    # Рейс круга подтверждается без этой проверки: второе плечо у него уже есть.
    leg = algorithm.node("leg")
    assert leg is not None and algorithm.follow(leg, "yes") == algorithm.node("leg_yes")
    spots = [(node.x, node.y) for node in algorithm.nodes]
    assert all(
        abs(ax - bx) >= 240 or abs(ay - by) >= 90
        for index, (ax, ay) in enumerate(spots)
        for bx, by in spots[index + 1 :]
    )


def test_return_search_stays_on_its_stage() -> None:
    """Поиск обратного груза — решение перед согласием: после ставки экспедитора рейса ещё нет."""
    document = default_document()
    document["nodes"].append({"id": "early_seek", "type": "seek_return", "x": 600, "y": 400})
    _relink(document, "instant", "yes", "early_seek")
    _relink(document, "early_seek", "next", "ready")
    with pytest.raises(AlgorithmError, match="Искать обратный груз"):
        parse_algorithm(document)
    # Сама оценка выезда писем не шлёт и стоит где угодно.
    anywhere = default_document()
    anywhere["nodes"].append({"id": "early_exit", "type": "exit_pays", "x": 600, "y": 400})
    _relink(anywhere, "instant", "yes", "early_exit")
    _relink(anywhere, "early_exit", "yes", "ready")
    _relink(anywhere, "early_exit", "no", "wait")
    parse_algorithm(anywhere)


def _without_exit(document: dict[str, Any]) -> dict[str, Any]:
    """Схема, какой её сохраняли до проверки выезда: к согласию ведёт прежняя связь."""
    kinds = {node["id"]: node["type"] for node in document["nodes"]}
    gone = {node_id for node_id, kind in kinds.items() if kind in {"exit_pays", "seek_return"}}
    after = {
        edge["from"]: edge["to"]
        for edge in document["edges"]
        if edge["from"] in gone and kinds[edge["from"]] == "exit_pays" and edge["port"] == "yes"
    }
    for edge in document["edges"]:
        if edge["to"] in after:
            edge["to"] = after[edge["to"]]
    document["nodes"] = [node for node in document["nodes"] if node["id"] not in gone]
    document["edges"] = [edge for edge in document["edges"] if edge["from"] not in gone and edge["to"] not in gone]
    return document


def test_saved_default_before_the_exit_check_gets_it() -> None:
    """Схема «по умолчанию» версии 7 при чтении получает выезд и поиск обратного груза."""
    old = _without_exit(default_document())
    assert not any(node["type"] in {"exit_pays", "seek_return"} for node in old["nodes"])
    parse_algorithm(dict(old))
    old["version"] = 7
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION and len(upgraded["nodes"]) == len(old["nodes"]) + 4
    algorithm = parse_algorithm(upgraded)
    for before, port, agree in (("after", "yes", "confirm"), ("own_ask", "no", "own_trip")):
        source = algorithm.node(before)
        assert source is not None
        check = algorithm.follow(source, port)
        assert check is not None and check.type == "exit_pays"
        direct = algorithm.follow(check, "yes")
        assert direct is not None and direct.node_id == agree
        seek = algorithm.follow(check, "no")
        assert seek is not None and seek.type == "seek_return"
        assert algorithm.follow(seek, "next") == direct
    # Подтверждение рейса круга осталось сразу за закрытием второго плеча.
    leg = algorithm.node("leg")
    assert leg is not None and algorithm.follow(leg, "yes") == algorithm.node("leg_yes")
    assert upgrade_document(upgraded) is upgraded
    spots = [(node.x, node.y) for node in algorithm.nodes]
    assert all(
        abs(ax - bx) >= 240 or abs(ay - by) >= 90
        for index, (ax, ay) in enumerate(spots)
        for bx, by in spots[index + 1 :]
    )


def test_current_scheme_without_the_exit_check_keeps_the_removal() -> None:
    """Файл нынешней версии без проверки её не получает: её сняли намеренно."""
    current = _without_exit(default_document())
    assert upgrade_document(current) is current
    algorithm = parse_algorithm(current)
    after = algorithm.node("after")
    assert after is not None and algorithm.follow(after, "yes") == algorithm.node("confirm")


def test_file_before_the_carrier_dialog_gets_the_check_in_both_chains() -> None:
    """Файл версии 3: цепочка своего груза приходит уже с проверкой, подтверждение рейса получает свою."""
    old = _without_initiative(_without_exit(default_document()))
    old["version"] = 3
    assert not any(node["type"] in {"exit_pays", "seek_return", "own_trip"} for node in old["nodes"])
    upgraded = upgrade_document(old)
    algorithm = parse_algorithm(upgraded)
    for before, port, agree in (("after", "yes", "confirm"), ("own_ask", "no", "own_trip")):
        source = algorithm.node(before)
        assert source is not None
        check = algorithm.follow(source, port)
        assert check is not None and check.type == "exit_pays"
        assert cast_id(algorithm.follow(check, "yes")) == agree
        seek = algorithm.follow(check, "no")
        assert seek is not None and seek.type == "seek_return" and cast_id(algorithm.follow(seek, "next")) == agree
    kinds = [node["type"] for node in upgraded["nodes"]]
    assert kinds.count("exit_pays") == 2 and kinds.count("seek_return") == 2


def test_every_direct_agreement_of_an_edited_scheme_gets_the_check() -> None:
    """Своя схема версии 7 с двумя подтверждениями прямого рейса: проверка встаёт перед каждым."""
    old = _without_exit(default_document())
    old["nodes"].append({"id": "rival", "type": "rival_better", "x": 3000, "y": 400, "flip": True})
    old["nodes"].append({"id": "quick", "type": "confirm", "x": 3000, "y": 600})
    _relink(old, "recheck", "yes", "rival")
    _relink(old, "rival", "yes", "stall")
    _relink(old, "rival", "no", "quick")
    old["version"] = 7
    algorithm = parse_algorithm(upgrade_document(old))
    checks = [node for node in algorithm.nodes if node.type == "exit_pays"]
    agreed = {cast_id(algorithm.follow(node, "yes")) for node in checks}
    assert agreed == {"confirm", "quick", "own_trip"}
    rival = algorithm.node("rival")
    assert rival is not None
    before_quick = algorithm.follow(rival, "no")
    assert before_quick is not None and before_quick.type == "exit_pays"


def cast_id(node: Any) -> str:
    assert node is not None
    return str(node.node_id)


def test_version_seven_at_the_node_cap_still_opens() -> None:
    """120 блоков и девять подтверждений: два блока на каждое, файл открывается."""
    nodes: list[dict[str, Any]] = [
        {"id": "start", "type": "start", "x": 0, "y": 0},
        {"id": "stop", "type": "decline", "x": 600, "y": 0, "params": {"reason": "no_truck"}},
        {"id": "deal", "type": "proposal", "x": 1200, "y": 0},
    ]
    edges = [
        {"from": "start", "port": "next", "to": "stop"},
        {"from": "deal", "port": "next", "to": "t0"},
    ]
    for index in range(9):
        nodes.append({"id": f"t{index}", "type": "has_trucks", "x": 1200, "y": 200 + index * 200})
        nodes.append({"id": f"c{index}", "type": "confirm", "x": 1600, "y": 200 + index * 200})
        edges.append({"from": f"t{index}", "port": "yes", "to": f"c{index}"})
        edges.append({"from": f"t{index}", "port": "no", "to": "c8" if index == 8 else f"t{index + 1}"})
    nodes += [
        {"id": f"s{index}", "type": "has_trucks", "x": 6000, "y": index * 100}
        for index in range(MAX_NODES - len(nodes))
    ]
    assert len(nodes) == MAX_NODES
    document = {"version": 7, "nodes": nodes, "edges": edges}
    parse_algorithm(dict(document, version=VERSION))
    upgraded = upgrade_document(document)
    assert len(upgraded["nodes"]) == MAX_NODES + 18
    parse_algorithm(upgraded)


def test_daily_agent_reads_the_search_step_and_what_follows(engine: WorldEngine) -> None:
    """В описании схемы для модели поиск обратного груза — шаг с продолжением, а не тупик."""
    outline = scheme_outline(engine.scenario.find_company("ТК1"))
    assert "«Выезд из города выгрузки окупается?»: да → подтверждение рейса; нет → «Искать обратный груз»." in outline
    assert "- «Искать обратный груз»: далее → подтверждение рейса." in outline


# --- Решение ТК ---


def _world(
    engine: WorldEngine,
    document: dict[str, Any] | None = None,
    *,
    below: tuple[str, ...] = ("kzn",),
    share: float = 0.0,
):
    """Эксп1 торгуется только с ТК1. Машины ТК1 стоят дома, в Москве.

    ``share`` — надбавка за выезд у ТК1. По умолчанию здесь 0: поиск обратного груза
    проверяется отдельно от неё.
    """
    document = default_document() if document is None else document
    document["params"]["exit_loss_share_pct"] = share
    _use(engine, "ТК1", document)
    sim = WorldSim(engine, _provider(engine.scenario, below=below), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    return sim


def _far_return_cargo(sim: WorldSim, price: float = BACK_PRICE) -> None:
    """Груз Эксп1 Казань → Москва. Из Москвы ТК1 называет 18 720 ₽ — выше потолка: диалог закрыт без ставки."""
    sim.add_cargo(_back(sim.engine.clock.now, price_rub=price))
    sim._settle()
    assert [kind for kind, _text in _dialog(sim, "C-BACK")] == ["ask_price", "quote"]
    assert _dialog(sim, "C-BACK")[1][1] == f"Готов от {_money(FAR_QUOTE)} ₽."
    conversation = sim.bus.find("Эксп1", "ТК1", "C-BACK")
    assert conversation is not None and not conversation.open
    assert sim.deals == {}


def _own_cargo(sim: WorldSim):
    """Свой груз ТК1 Москва → Казань: цена проходит порог машины, рейс берётся одним."""
    cargo = _flat(
        sim.engine.clock.now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",), price_rub=OWN_PRICE
    )
    sim.add_cargo(cargo)
    return cargo


def test_trip_into_a_losing_city_finds_the_return_cargo_at_once(engine: WorldEngine) -> None:
    """Ставки из Казани ниже себестоимости: рейс назначен — ТК сразу пишет экспедитору обратного груза."""
    sim = _world(engine)
    _far_return_cargo(sim)
    _own_cargo(sim)
    sim._settle()
    outlook = sim._exit_outlook("ТК1", "kzn")
    assert outlook is not None and outlook.below_cost
    asks = _seeks(sim)
    assert len(asks) == 1
    ask = asks[0]
    assert ask["cargo_id"] == "C-BACK" and ask["with_cargo_id"] == "C-OWN" and ask["exit_city"] == "kzn"
    assert (ask["exit_rate_rub"], ask["exit_cost_rub"], ask["exit_profit_rub"]) == (
        outlook.rate_rub,
        outlook.cost_rub,
        outlook.profit_rub,
    )
    # Экспедитор называет ставку на этот момент. Она держит круг со взятым рейсом: сделку предлагает ТК.
    assert _dialog(sim, "C-BACK")[2:] == [
        ("round_ask", "Ищу обратный груз после выгрузки в Казани. Груз C-BACK ещё в силе? Какая ставка?"),
        ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(BACK_RATE)} ₽."),
        ("propose_deal", f"Предлагаю заключить сделку по ставке {_money(BACK_RATE)} ₽."),
        ("deal_confirm", "Подтверждаю перевозку."),
        ("scheduled", f"Рейс назначен, сделка {sim.deals['C-BACK'].deal_id}."),
    ]
    there, back = sim.deals["C-OWN"], sim.deals["C-BACK"]
    assert there.kind == "own_fleet" and back.kind == "carriage" and back.carrier_rate_rub == BACK_RATE
    assert there.truck_id == back.truck_id
    assert there.pair_cargo_id == "C-BACK" and back.pair_cargo_id == "C-OWN"
    assert sim.plans["C-OWN"].unload_end <= sim.plans["C-BACK"].load_start
    assert sim.plans["C-BACK"].deadhead_km == 0
    conversation = sim.bus.find("Эксп1", "ТК1", "C-BACK")
    assert conversation is not None and not conversation.open
    # Рейс круга сам обратного груза не ищет.
    assert len(_seeks(sim)) == 1 and sim.carrier._return_due == [] and sim.carrier._pending == {}
    # В журнале карточки груза вопрос ТК и ответ экспедитора видны своими строками.
    titles = [row["card_title"] for row in _cargo_messages(sim, "C-BACK")]
    assert "ТК1 → Эксп1: Ищу обратный груз. Ещё в силе? Какая ставка?" in titles
    assert f"Эксп1 → ТК1: В силе, ставка {_money(BACK_RATE)} ₽." in titles


def test_trip_into_a_city_that_pays_is_taken_without_the_search(engine: WorldEngine) -> None:
    """Ставки из города выгрузки не ниже себестоимости: обратный груз не ищется."""
    sim = _world(engine, below=())
    _far_return_cargo(sim)
    _own_cargo(sim)
    sim._settle()
    assert _seeks(sim) == [] and set(sim.deals) == {"C-OWN"}
    assert sim.carrier._return_wanted == set()


def test_scheme_without_the_exit_check_takes_the_trip_without_the_search(engine: WorldEngine) -> None:
    """Проверку выезда сняли со схемы: ТК берёт рейс и обратный груз не ищет."""
    sim = _world(engine, _without_exit(default_document()))
    _far_return_cargo(sim)
    _own_cargo(sim)
    sim._settle()
    assert _seeks(sim) == [] and set(sim.deals) == {"C-OWN"}


def test_forwarder_trip_into_a_losing_city_starts_the_same_search(engine: WorldEngine) -> None:
    """Груз экспедитора в город, откуда ставки ниже себестоимости: проверка стоит перед «Подтвердить рейс»."""
    sim = _world(engine)
    # Ставка обратного груза 9 350 ₽ ниже его себестоимости: круг при запросе ставки не собрался.
    _far_return_cargo(sim, price=11_000)
    sim.add_cargo(_flat(engine.clock.now, price_rub=14_000))
    sim.run_until(engine.clock.now + timedelta(minutes=30))
    assert set(sim.deals) == {"C-EXT"} and sim.deals["C-EXT"].pair_cargo_id is None
    asks = _seeks(sim)
    assert len(asks) == 1 and asks[0]["cargo_id"] == "C-BACK" and asks[0]["with_cargo_id"] == "C-EXT"
    # Ставка по-прежнему ниже себестоимости обратного плеча: сделки нет, правила круга не меняются.
    assert _dialog(sim, "C-BACK")[-1] == ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(9_350)} ₽.")
    assert sim.carrier._pending == {}


def test_round_found_while_quoting_needs_no_search(engine: WorldEngine) -> None:
    """Обратный груз нашёлся ещё при расчёте ставки: рейс берётся кругом и проверку выезда не проходит."""
    sim = _world(engine)
    _far_return_cargo(sim)
    sim.add_cargo(_flat(engine.clock.now, price_rub=14_000))
    sim.run_until(engine.clock.now + timedelta(minutes=30))
    assert set(sim.deals) == {"C-EXT", "C-BACK"}
    assert sim.deals["C-EXT"].pair_cargo_id == "C-BACK" and sim.deals["C-EXT"].truck_id == sim.deals["C-BACK"].truck_id
    assert _seeks(sim) == [] and sim.carrier._return_wanted == set()


def test_lot_won_by_another_carrier_starts_no_search(engine: WorldEngine) -> None:
    """Вопросы уходят только когда рейс назначен: проигравшая общий лот ТК обратный груз не ищет."""
    sim = _world(engine)
    _far_return_cargo(sim)
    lot = _flat(
        engine.clock.now,
        cargo_id="C-LOT",
        owner_company_id=None,
        visibility=("ТК1", "ТК2"),
        shared=True,
        price_rub=40_000,
    )
    sim.add_cargo(lot)
    sim.carrier._want_return("ТК2", lot)
    sim._settle()
    assert sim.deals["C-LOT"].carrier_id == "ТК1"
    # Решение проигравшей ТК больше не ждёт рейса, вопросов от неё нет.
    assert sim.carrier._return_wanted == set()
    assert {message.sender for message in sim.bus.messages.values() if (message.envelope or {}).get("seek")} == {"ТК1"}


def _booked_to_kazan(sim: WorldSim):
    """Свой рейс ТК1 Москва → Казань уже назначен, без решения искать обратный груз."""
    cargo = _own_cargo(sim)
    plan = sim._best_plan("ТК1", cargo, external=False)
    assert plan is not None
    assert sim.carrier.book_plan(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None, negotiate=False) is None
    assert _seeks(sim) == []
    return cargo, plan


def _remember(sim: WorldSim, cargo, *, state: str = "quoted", reason: str | None = None) -> Offer:
    """ТК1 помнит груз экспедитора: запрос цены в заданном состоянии."""
    sim.add_cargo(cargo)
    offer = Offer(
        offer_id=f"O-{cargo.cargo_id}",
        cargo_id=cargo.cargo_id,
        forwarder_id="Эксп1",
        carrier_id="ТК1",
        round=1,
        rate_rub=0.0,
        state=state,
        reason=reason,
        ask_price=True,
    )
    sim.offers[offer.offer_id] = offer
    sim.carrier._remember(offer)
    return offer


def _from_kazan(now, cargo_id: str, **fields: Any):
    return _flat(now, cargo_id=cargo_id, origin="kzn", origin_city_id=80, dest="msk", dest_city_id=3611, **fields)


def test_search_asks_only_about_cargo_the_truck_can_take_next(engine: WorldEngine) -> None:
    sim = _world(engine)
    trip, plan = _booked_to_kazan(sim)
    now = engine.clock.now
    _remember(sim, _from_kazan(now, "C-NEAR"))
    # Живой опрос уже идёт: груз в торге.
    _remember(sim, _from_kazan(now, "C-LIVE"), state="sent")
    # Груз уже забрали.
    gone = _from_kazan(now, "C-GONE")
    _remember(sim, gone)
    gone.state = "assigned"
    # Общий лот на доске ТК1: его она берёт сама, без вопроса экспедитору.
    _remember(sim, _from_kazan(now, "C-SEEN", shared=True, visibility=("ТК1", "Эксп1")))
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    assert [ask["cargo_id"] for ask in _seeks(sim)] == ["C-NEAR"]
    # Вопрос ждёт ответа и разбирается схемой от входа «Экспедитор ответил на вопрос ТК».
    assert [item.memory_cargo_id for item in sim.carrier._pending.values()] == ["C-NEAR"]
    # Второй раз о том же грузе после того же рейса ТК не спрашивает.
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 0
    assert len(_seeks(sim)) == 1


def test_search_asks_about_cargo_from_the_unloading_city_oldest_first(engine: WorldEngine) -> None:
    """Обратный груз грузится в городе выгрузки. Сначала тот, что ждёт дольше, не больше трёх вопросов."""
    sim = _world(engine)
    trip, plan = _booked_to_kazan(sim)
    now = engine.clock.now
    # Груз из Самары (362 км от Казани) машину из Казани не вывозит: о нём ТК не спрашивает.
    _remember(sim, _flat(now, cargo_id="C-SAM", origin="sam", origin_city_id=220, dest="msk", dest_city_id=3611))
    for index, minutes in enumerate((5, 30, 10, 20)):
        _remember(sim, _from_kazan(now - timedelta(minutes=minutes), f"C-K{index}"))
    assert RETURN_ASK_LIMIT == 3
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == RETURN_ASK_LIMIT
    assert [ask["cargo_id"] for ask in _seeks(sim)] == ["C-K1", "C-K3", "C-K2"]
    truck = engine.trucks[plan.truck_id]
    assert plan_trip(engine, truck, sim.cargos["C-K1"]).deadhead_km == 0  # type: ignore[union-attr]


def _answer(sim: WorldSim) -> None:
    sim._forwarder_inbox("Эксп1")
    sim.carrier._read_inbox("ТК1")


def test_rate_below_the_round_rules_leaves_the_return_cargo(engine: WorldEngine) -> None:
    """Экспедитор назвал ставку ниже себестоимости обратного плеча: сделки нет, диалог слот не занимает."""
    sim = _world(engine)
    _far_return_cargo(sim, price=11_000)
    trip, plan = _booked_to_kazan(sim)
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    conversation = sim.bus.find("Эксп1", "ТК1", "C-BACK")
    assert conversation is not None and conversation.open
    _answer(sim)
    assert _dialog(sim, "C-BACK")[-1] == ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(9_350)} ₽.")
    assert set(sim.deals) == {"C-OWN"} and not conversation.open
    assert sim.carrier._pending == {} and sim.carrier._return_dialogs == {}


def test_return_cargo_that_is_gone_closes_the_dialog(engine: WorldEngine) -> None:
    """Груз уже забрали: «уже не предлагаю», сделки нет, диалог, открытый вопросом ТК, закрыт."""
    sim = _world(engine)
    _far_return_cargo(sim)
    trip, plan = _booked_to_kazan(sim)
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    conversation = sim.bus.find("Эксп1", "ТК1", "C-BACK")
    assert conversation is not None and conversation.open
    sim.cargos["C-BACK"].state = "expired"
    _answer(sim)
    assert _dialog(sim, "C-BACK")[-1] == ("round_answer", "Нет, груз C-BACK уже не предлагаю.")
    assert set(sim.deals) == {"C-OWN"} and not conversation.open


def test_answer_chain_of_the_scheme_decides_whether_the_return_cargo_is_taken(engine: WorldEngine) -> None:
    """Сделку по обратному грузу предлагает блок «Предложить сделку одним рейсом»: без него её нет."""
    document = default_document()
    _relink(document, "answer_pair", "no", "answer_done")
    sim = _world(engine, document)
    _far_return_cargo(sim)
    _own_cargo(sim)
    sim._settle()
    assert len(_seeks(sim)) == 1
    assert _dialog(sim, "C-BACK")[-1] == ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(BACK_RATE)} ₽.")
    assert set(sim.deals) == {"C-OWN"}


# --- Надбавка за выезд ---

# Число схемы, по умолчанию 50 %. Выезд из Казани в этих тестах: ставка 10 732 ₽ при себестоимости 13 416 ₽ — убыток 2 684 ₽.
KAZAN_LOSS = 2_684
# Порог прямого рейса Москва → Казань без надбавки: себестоимость 10 000 ₽ и маржа выезда из дома 12 п.
DIRECT = 11_200


def _share(share: float, document: dict[str, Any] | None = None) -> dict[str, Any]:
    """Схема, где ТК закладывает в прямой рейс эту долю убытка выезда из города выгрузки."""
    document = default_document() if document is None else document
    document["params"]["exit_loss_share_pct"] = share
    return document


def test_exit_surcharge_is_a_share_of_the_exit_loss() -> None:
    losing = ExitOutlook(rate_rub=53_720, cost_rub=65_133, lanes=8)
    assert exit_surcharge_rub(losing, 100) == 11_413
    # Половина рубля — вверх.
    assert exit_surcharge_rub(losing, 50) == 5_707
    assert exit_surcharge_rub(losing, 0) == 0
    # Выезд окупается или оценить его нечем — надбавки нет.
    assert exit_surcharge_rub(ExitOutlook(rate_rub=100, cost_rub=100, lanes=1), 100) == 0
    assert exit_surcharge_rub(None, 100) == 0


def test_surcharge_share_is_a_scheme_number_and_starts_at_half() -> None:
    assert DEFAULT_ALGORITHM.params.exit_loss_share_pct == 50
    # Файл, сохранённый до этого числа, читается с тем же значением по умолчанию.
    old = default_document()
    del old["params"]["exit_loss_share_pct"]
    assert parse_algorithm(old) == DEFAULT_ALGORITHM
    # Ноль выключает надбавку, отрицательной она не бывает.
    assert parse_algorithm(_share(0)).params.exit_loss_share_pct == 0
    with pytest.raises(AlgorithmError, match="Надбавка за выезд"):
        parse_algorithm(_share(-1))


def test_builtin_scheme_charges_half_of_the_exit_loss(engine: WorldEngine) -> None:
    """Встроенная схема без правок: в прямой рейс в Казань заложена половина убытка выезда."""
    sim = WorldSim(engine, _provider(engine.scenario), seed=3)
    cargo = _flat(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    detail = sim.carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None and detail["exit_rub"] == KAZAN_LOSS // 2
    assert detail["rate_rub"] == DIRECT + KAZAN_LOSS // 2


def test_direct_rate_into_a_losing_city_carries_the_surcharge(engine: WorldEngine) -> None:
    """Половина убытка выезда из Казани входит в порог и в «Готов от» прямого рейса туда."""
    sim = _world(engine, share=50)
    outlook = sim._exit_outlook("ТК1", "kzn")
    assert outlook is not None and outlook.profit_rub == -KAZAN_LOSS
    surcharge = KAZAN_LOSS // 2
    cargo = _flat(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    detail = sim.carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None
    assert detail["rate_rub"] == DIRECT + surcharge and detail["exit_rub"] == surcharge
    # Маржа машины считается отдельно от надбавки.
    assert detail["margin_rub"] == 1_200 and detail["margin_pct"] == 12
    assert sim.carrier._decide("ТК1", cargo, DIRECT + surcharge - 1)[0] == "low_rate"
    assert sim.carrier._decide("ТК1", cargo, DIRECT + surcharge)[0] is None
    sim._settle()
    assert _dialog(sim, "C-EXT")[1] == ("quote", f"Готов от {_money(DIRECT + surcharge)} ₽.")
    titles = [row["card_title"] for row in _cargo_messages(sim, "C-EXT")]
    breakdown = f"(рейс {_money(10_000)} + маржа {_money(1_200)} (12%) + выезд {_money(surcharge)}"
    assert any(title.endswith(breakdown) for title in titles)


def test_rate_into_a_city_that_pays_has_no_surcharge(engine: WorldEngine) -> None:
    sim = _world(engine, share=50, below=())
    cargo = _flat(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    detail = sim.carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None and detail["rate_rub"] == DIRECT and "exit_rub" not in detail


def test_own_cargo_into_a_losing_city_waits_for_the_surcharge(engine: WorldEngine) -> None:
    """Свой груз в город, откуда выезд ниже себестоимости, едет, только когда цена покрыла и надбавку."""
    sim = _world(engine, share=100)
    cargo = _own_cargo(sim)
    cargo.price_rub = float(DIRECT + KAZAN_LOSS - 1)
    sim._settle()
    assert sim.deals == {}
    cargo.price_rub += 1
    sim._settle()
    assert sim.deals["C-OWN"].kind == "own_fleet"


def test_next_trip_after_a_surcharged_trip_may_run_below_cost_within_it(engine: WorldEngine) -> None:
    """За рейсом с надбавкой следующее плечо может быть ниже себестоимости на эту надбавку."""
    sim = _world(engine, share=100, below=("kzn", "sam"))
    trip = _own_cargo(sim)
    trip.price_rub = float(DIRECT + KAZAN_LOSS)
    sim._settle()
    assert sim.deals["C-OWN"].carrier_rate_rub == DIRECT + KAZAN_LOSS
    home = _back(engine.clock.now, price_rub=20_000)
    sim.add_cargo(home)
    # Без надбавки второе плечо стоит 10 240 ₽: себестоимость 10 000 ₽ и 20 % к 1 200 ₽ прибыли первого.
    # Надбавка первого рейса считается деньгами этого плеча: сумма двух ставок и порог круга те же.
    floor = 10_240 - KAZAN_LOSS
    assert floor < 10_000
    assert sim.carrier._exit_allowance("ТК1", trip, home) == KAZAN_LOSS
    assert sim.carrier._min_rate("ТК1", home) == floor
    assert sim.carrier._decide("ТК1", home, floor)[0] is None
    assert sim.carrier._decide("ТК1", home, floor - 1)[0] == "low_rate"
    # В другой город с убыточным выездом машина за эти деньги не едет: допуска нет.
    samara = _flat(engine.clock.now, cargo_id="C-SAM", origin="kzn", origin_city_id=80, dest="sam", dest_city_id=220)
    sim.add_cargo(samara)
    assert sim.carrier._exit_allowance("ТК1", trip, samara) == 0


def test_without_the_share_the_next_trip_still_covers_its_cost(engine: WorldEngine) -> None:
    """Доля 0: надбавки и допуска нет, второе плечо по-прежнему не ниже своей себестоимости."""
    sim = _world(engine)
    trip = _own_cargo(sim)
    trip.price_rub = float(DIRECT)
    sim._settle()
    home = _back(engine.clock.now, price_rub=20_000)
    sim.add_cargo(home)
    assert sim.carrier._exit_allowance("ТК1", trip, home) == 0
    assert sim.carrier._min_rate("ТК1", home) == 10_240


def test_search_skips_return_cargo_into_another_losing_city(engine: WorldEngine) -> None:
    """Обратный груз из Казани в Самару, откуда выезд тоже ниже себестоимости, ТК не ищет."""
    sim = _world(engine, below=("kzn", "sam"))
    trip, plan = _booked_to_kazan(sim)
    now = engine.clock.now
    _remember(sim, _flat(now, cargo_id="C-SAM", origin="kzn", origin_city_id=80, dest="sam", dest_city_id=220))
    _remember(sim, _from_kazan(now, "C-MSK"))
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    assert [ask["cargo_id"] for ask in _seeks(sim)] == ["C-MSK"]


def test_surcharge_pays_for_a_return_cargo_below_its_cost(engine: WorldEngine) -> None:
    """Свой рейс с надбавкой, обратный груз за 9 350 ₽ при себестоимости 10 000 ₽: круг берётся."""
    sim = _world(engine, share=100)
    _far_return_cargo(sim, price=11_000)
    trip = _own_cargo(sim)
    trip.price_rub = 14_000.0
    sim._settle()
    assert len(_seeks(sim)) == 1
    assert _dialog(sim, "C-BACK")[2:] == [
        ("round_ask", "Ищу обратный груз после выгрузки в Казани. Груз C-BACK ещё в силе? Какая ставка?"),
        ("round_answer", f"Да, груз C-BACK в силе, ставка {_money(9_350)} ₽."),
        ("propose_deal", f"Предлагаю заключить сделку по ставке {_money(9_350)} ₽."),
        ("deal_confirm", "Подтверждаю перевозку."),
        ("scheduled", f"Рейс назначен, сделка {sim.deals['C-BACK'].deal_id}."),
    ]
    there, back = sim.deals["C-OWN"], sim.deals["C-BACK"]
    assert back.carrier_rate_rub == 9_350 and there.truck_id == back.truck_id
    assert there.pair_cargo_id == "C-BACK" and back.pair_cargo_id == "C-OWN"
    # Круг целиком по-прежнему выше порога: 14 000 + 9 350 при себестоимости 20 000 ₽.
    assert there.carrier_rate_rub + back.carrier_rate_rub > 20_000 * 1.05
    # Надбавка записана в сделке прямого рейса. У плеча, взятого в круг, её нет.
    assert there.exit_rub == KAZAN_LOSS and back.exit_rub == 0


def test_trip_booked_without_the_surcharge_gets_no_allowance_later(engine: WorldEngine) -> None:
    """Рейс взят при доле 0, потом долю подняли: допуска за надбавку, которой в ставке не было, нет."""
    sim = _world(engine, share=0)
    trip = _own_cargo(sim)
    trip.price_rub = float(DIRECT)
    sim._settle()
    assert sim.deals["C-OWN"].exit_rub == 0
    home = _back(engine.clock.now, price_rub=20_000)
    sim.add_cargo(home)
    assert sim.carrier._min_rate("ТК1", home) == 10_240
    # Так число меняет и дневной агент: схема компании заменяется, пока рейс ещё идёт.
    _use(engine, "ТК1", _share(100))
    assert sim.carrier._exit_surcharge("ТК1", trip) == KAZAN_LOSS
    assert sim.carrier._exit_allowance("ТК1", trip, home) == 0
    assert sim.carrier._min_rate("ТК1", home) == 10_240


def test_surcharge_paid_at_booking_survives_a_later_change_of_the_share(engine: WorldEngine) -> None:
    """Рейс взят с надбавкой, потом долю обнулили: уже оплаченный выезд у следующего рейса не отнимается."""
    sim = _world(engine, share=100)
    trip = _own_cargo(sim)
    trip.price_rub = float(DIRECT + KAZAN_LOSS)
    sim._settle()
    assert sim.deals["C-OWN"].exit_rub == KAZAN_LOSS
    home = _back(engine.clock.now, price_rub=20_000)
    sim.add_cargo(home)
    _use(engine, "ТК1", _share(0))
    assert sim.carrier._exit_surcharge("ТК1", trip) == 0
    assert sim.carrier._exit_allowance("ТК1", trip, home) == KAZAN_LOSS
    assert sim.carrier._min_rate("ТК1", home) == 10_240 - KAZAN_LOSS


def test_search_blocked_by_the_dialog_limit_is_repeated(engine: WorldEngine) -> None:
    """Лимит диалогов занят: вопрос не ушёл, но рейс остаётся в очереди поиска и спросит, когда слот освободится."""
    sim = _world(engine)
    trip, _plan = _booked_to_kazan(sim)
    _remember(sim, _from_kazan(engine.clock.now, "C-NEAR"))
    sim.carrier._return_due.append(("ТК1", trip.cargo_id))
    limit = sim.bus.dialog_limit
    sim.bus.dialog_limit = 0
    assert not sim.carrier._seek_return_cargo("ТК1")
    assert _seeks(sim) == [] and sim.carrier._return_due == [("ТК1", trip.cargo_id)]
    sim.bus.dialog_limit = limit
    assert sim.carrier._seek_return_cargo("ТК1")
    assert [ask["cargo_id"] for ask in _seeks(sim)] == ["C-NEAR"]
    assert sim.carrier._return_due == [] and sim.carrier._return_retry == set()
