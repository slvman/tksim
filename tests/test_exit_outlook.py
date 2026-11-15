"""Выезд из города выгрузки по средним ставкам ATI и поиск обратного груза для круга.

Прежде чем согласиться на прямой рейс, ТК смотрит, по какой ставке и с каким доходом машина
уедет из города выгрузки. Ставки оттуда ниже себестоимости — ТК сразу ищет обратный груз:
как только рейс назначен, пишет экспедиторам запомненных грузов, и те заново спрашивают ставку.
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
from tksim.agents.rules import ExitOutlook, exit_outlook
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
from tksim.sim.types import Offer
from tksim.web.feed import _cargo_messages
from tksim.world.engine import WorldEngine

SNAPSHOT = Path(__file__).parents[1] / "data" / "average_prices_2026-11-01.json"
# Москва → Казань и обратно стоит ТК по 10 000 ₽. Порожние 830 км — ещё 8 000 ₽.
# Из Москвы за грузом Казань → Москва ТК1 готова от 18 720 ₽: подача из дома, маржа 4 п.
FAR_QUOTE = 18_720
# Рейс в Казань берётся прямой ставкой: выезд из дома, маржа 12 п.
OUT_QUOTE = 11_200
# После взятого рейса обратный груз — второе плечо круга: себестоимость 10 000 ₽ и прибавка
# 20 % к 1 200 ₽ прибыли первого плеча.
ROUND_QUOTE = 10_240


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
                    "upper_rub_per_km": per_km + 1,
                    "bottom_rub_per_km": per_km - 1,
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


def _world(engine: WorldEngine, document: dict[str, Any] | None = None, *, below: tuple[str, ...] = ("kzn",)):
    """Эксп1 торгуется только с ТК1. Машины ТК1 стоят дома, в Москве."""
    if document is not None:
        _use(engine, "ТК1", document)
    sim = WorldSim(engine, _provider(engine.scenario, below=below), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    return sim


def _far_return_cargo(sim: WorldSim) -> None:
    """Груз Эксп1 Казань → Москва. Из Москвы ТК1 называет 18 720 ₽ — выше потолка: диалог закрыт без ставки."""
    sim.add_cargo(_back(sim.engine.clock.now, price_rub=13_000))
    sim._settle()
    assert _dialog(sim, "C-BACK") == [
        ("ask_price", _dialog(sim, "C-BACK")[0][1]),
        ("quote", f"Готов от {FAR_QUOTE:,} ₽.".replace(",", "\u00a0")),
    ]
    assert not sim.bus.find("Эксп1", "ТК1", "C-BACK").open  # type: ignore[union-attr]
    assert sim.deals == {}


def _take_trip_to_kazan(sim: WorldSim) -> None:
    """Эксп1 предлагает Москва → Казань, ТК1 берёт рейс прямой ставкой 11 200 ₽."""
    sim.add_cargo(_flat(sim.engine.clock.now, price_rub=14_000))
    sim.run_until(sim.engine.clock.now + timedelta(minutes=30))
    assert "C-EXT" in sim.deals and sim.deals["C-EXT"].carrier_rate_rub == OUT_QUOTE


def test_trip_into_a_losing_city_finds_the_return_cargo_at_once(engine: WorldEngine) -> None:
    """Ставки из Казани ниже себестоимости: рейс назначен — ТК сразу пишет экспедитору обратного груза."""
    sim = _world(engine)
    _far_return_cargo(sim)
    _take_trip_to_kazan(sim)
    outlook = sim._exit_outlook("ТК1", "kzn")
    assert outlook is not None and outlook.below_cost
    asks = _seeks(sim)
    assert len(asks) == 1
    ask = asks[0]
    assert ask["cargo_id"] == "C-BACK" and ask["with_cargo_id"] == "C-EXT" and ask["exit_city"] == "kzn"
    assert (ask["exit_rate_rub"], ask["exit_cost_rub"], ask["exit_profit_rub"]) == (
        outlook.rate_rub,
        outlook.cost_rub,
        outlook.profit_rub,
    )
    # Экспедитор отвечает и заново спрашивает ставку: ТК называет её уже с учётом взятого рейса.
    lines = _dialog(sim, "C-BACK")
    start = lines.index(
        ("round_ask", "Ищу обратный груз после выгрузки в Казани. Груз C-BACK ещё в силе? Какая ставка?")
    )
    assert lines[start + 1] == ("round_answer", "Да, груз C-BACK в силе, ставка ещё не названа.")
    assert lines[start + 2][0] == "ask_price" and lines[start + 2][1].endswith("какая ставка на перевозку?")
    assert lines[start + 3] == ("quote", f"Готов от {ROUND_QUOTE:,} ₽.".replace(",", "\u00a0"))
    # Новая ставка укладывается в потолок экспедитора: обычный торг доводит обратный груз до сделки.
    sim.run_until(sim.engine.clock.now + timedelta(minutes=60))
    assert set(sim.deals) == {"C-EXT", "C-BACK"}
    there, back = sim.deals["C-EXT"], sim.deals["C-BACK"]
    assert there.truck_id == back.truck_id and back.carrier_rate_rub == ROUND_QUOTE
    assert there.pair_cargo_id == "C-BACK" and back.pair_cargo_id == "C-EXT"
    assert sim.plans["C-EXT"].unload_end <= sim.plans["C-BACK"].load_start
    assert sim.plans["C-BACK"].deadhead_km == 0
    # Рейс круга сам обратного груза не ищет.
    assert len(_seeks(sim)) == 1
    # В журнале карточки груза вопрос ТК виден своей строкой, а новый запрос цены склеен с новой ставкой.
    titles = [row["card_title"] for row in _cargo_messages(sim, "C-BACK")]
    assert "ТК1 → Эксп1: Ищу обратный груз. Ещё в силе? Какая ставка?" in titles
    assert titles.count("Эксп1 → ТК1: В силе, ставка ещё не названа.") == 2
    quote = f"Эксп1 → ТК1: запрос цены — готов от {ROUND_QUOTE:,} (".replace(",", "\u00a0")
    assert any(title.startswith(quote) and title.endswith("+ круг") for title in titles)
    assert not any(row["detail"]["kind"] == "quote" for row in _cargo_messages(sim, "C-BACK"))


def test_trip_into_a_city_that_pays_is_taken_without_the_search(engine: WorldEngine) -> None:
    """Ставки из города выгрузки не ниже себестоимости: обратный груз не ищется."""
    sim = _world(engine, below=())
    _far_return_cargo(sim)
    _take_trip_to_kazan(sim)
    assert _seeks(sim) == [] and set(sim.deals) == {"C-EXT"}
    assert sim.carrier._return_wanted == set()


def test_scheme_without_the_exit_check_takes_the_trip_without_the_search(engine: WorldEngine) -> None:
    """Проверку выезда сняли со схемы: ТК берёт рейс и обратный груз не ищет."""
    sim = _world(engine, _without_exit(default_document()))
    _far_return_cargo(sim)
    _take_trip_to_kazan(sim)
    assert _seeks(sim) == [] and set(sim.deals) == {"C-EXT"}


def test_own_cargo_into_a_losing_city_starts_the_same_search(engine: WorldEngine) -> None:
    """Свой груз ТК в город, откуда ставки ниже себестоимости: машина назначена — ТК ищет обратный груз."""
    sim = _world(engine)
    _far_return_cargo(sim)
    sim.add_cargo(_flat(engine.clock.now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",), price_rub=12_000))
    sim._settle()
    assert sim.deals["C-OWN"].kind == "own_fleet"
    asks = _seeks(sim)
    assert len(asks) == 1 and asks[0]["cargo_id"] == "C-BACK" and asks[0]["with_cargo_id"] == "C-OWN"
    assert ("quote", f"Готов от {ROUND_QUOTE + 160:,} ₽.".replace(",", "\u00a0")) in _dialog(sim, "C-BACK")


def test_lot_won_by_another_carrier_starts_no_search(engine: WorldEngine) -> None:
    """Вопросы уходят только когда рейс назначен: проигравшая общий лот ТК обратный груз не ищет."""
    sim = _world(engine)
    _far_return_cargo(sim)
    lot = _flat(engine.clock.now, cargo_id="C-LOT", owner_company_id=None, visibility=("ТК1", "ТК2"), shared=True, price_rub=40_000)
    sim.add_cargo(lot)
    sim.carrier._want_return("ТК2", lot)
    sim._settle()
    assert sim.deals["C-LOT"].carrier_id == "ТК1"
    # Решение проигравшей ТК больше не ждёт рейса, вопросов от неё нет.
    assert sim.carrier._return_wanted == set()
    assert {message.sender for message in sim.bus.messages.values() if (message.envelope or {}).get("seek")} == {"ТК1"}


def _booked_to_kazan(sim: WorldSim):
    """Свой рейс ТК1 Москва → Казань уже назначен, без решения искать обратный груз."""
    cargo = _flat(sim.engine.clock.now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",), price_rub=12_000)
    sim.add_cargo(cargo)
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


def test_search_asks_only_about_cargo_the_truck_can_take_next(engine: WorldEngine) -> None:
    sim = _world(engine)
    trip, plan = _booked_to_kazan(sim)
    now = engine.clock.now
    kazan = dict(origin="kzn", origin_city_id=80)
    _remember(sim, _flat(now, cargo_id="C-NEAR", dest="msk", dest_city_id=3611, **kazan))
    # Живой опрос уже идёт: груз в торге.
    _remember(sim, _flat(now, cargo_id="C-LIVE", dest="msk", dest_city_id=3611, **kazan), state="sent")
    # Отказ «не успеть к погрузке»: экспедитор эту ТК по грузу не опрашивает.
    _remember(sim, _flat(now, cargo_id="C-LATE", dest="msk", dest_city_id=3611, **kazan), state="declined", reason="late")
    # Груз уже забрали.
    gone = _flat(now, cargo_id="C-GONE", dest="msk", dest_city_id=3611, **kazan)
    _remember(sim, gone)
    gone.state = "assigned"
    # Общий лот на доске ТК1: его она берёт сама, без вопроса экспедитору.
    _remember(sim, _flat(now, cargo_id="C-SEEN", dest="msk", dest_city_id=3611, shared=True, visibility=("ТК1", "Эксп1"), **kazan))
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    assert [ask["cargo_id"] for ask in _seeks(sim)] == ["C-NEAR"]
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
        _remember(
            sim,
            _flat(
                now - timedelta(minutes=minutes),
                cargo_id=f"C-K{index}",
                origin="kzn",
                origin_city_id=80,
                dest="msk",
                dest_city_id=3611,
            ),
        )
    assert RETURN_ASK_LIMIT == 3
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == RETURN_ASK_LIMIT
    assert [ask["cargo_id"] for ask in _seeks(sim)] == ["C-K1", "C-K3", "C-K2"]
    truck = engine.trucks[plan.truck_id]
    assert plan_trip(engine, truck, sim.cargos["C-K1"]).deadhead_km == 0  # type: ignore[union-attr]


def test_forwarder_closes_the_dialog_when_the_cargo_is_gone(engine: WorldEngine) -> None:
    """Груз уже забрали: «уже не предлагаю», ставку заново не спрашивают, диалог слот не занимает."""
    sim = _world(engine)
    _far_return_cargo(sim)
    trip, plan = _booked_to_kazan(sim)
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    conversation = sim.bus.find("Эксп1", "ТК1", "C-BACK")
    assert conversation is not None and conversation.open
    sim.cargos["C-BACK"].state = "expired"
    sim._forwarder_inbox("Эксп1")
    assert _dialog(sim, "C-BACK")[-1] == ("round_answer", "Нет, груз C-BACK уже не предлагаю.")
    assert not conversation.open
    assert len(_envelopes(sim, "ask_price")) == 1


def test_withdrawn_request_still_gets_a_fresh_price_request(engine: WorldEngine) -> None:
    """Прежний запрос цены экспедитор уже снял, но груз ищет машину: ТК получает новый запрос цены."""
    sim = _world(engine)
    _far_return_cargo(sim)
    old = sim.offers[sim.negotiations["C-BACK"].offered["ТК1"]]
    old.state = "released"
    trip, plan = _booked_to_kazan(sim)
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    sim._forwarder_inbox("Эксп1")
    lines = _dialog(sim, "C-BACK")
    assert lines[-2] == ("round_answer", "Да, груз C-BACK в силе, ставка ещё не названа.")
    assert lines[-1][0] == "ask_price"
    fresh = sim.negotiations["C-BACK"].offered["ТК1"]
    assert fresh != old.offer_id
    # Обычный вопрос «ещё в силе?» по снятому запросу остаётся без новой цены: «уже не предлагаю».
    sim.carrier._read_inbox("ТК1")
    quoted = sim.offers[fresh]
    assert quoted.state == "quoted" and quoted.counter_rate_rub == ROUND_QUOTE + 160


def test_new_round_waits_for_the_fresh_rate_of_the_searching_carrier(engine: WorldEngine) -> None:
    """Срок нового раунда уже подошёл, но ТК только что спросили заново: раунд идёт уже по её новой ставке."""
    sim = _world(engine)
    _far_return_cargo(sim)
    trip, plan = _booked_to_kazan(sim)
    negotiation = sim.negotiations["C-BACK"]
    negotiation.next_round_at = engine.clock.now
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    sim.forwarder._forwarders()
    # Новый запрос цены ушёл, а ставка раунда его не обгоняет.
    assert [kind for kind, _text in _dialog(sim, "C-BACK")][-2:] == ["round_answer", "ask_price"]
    sim.carrier._carriers()
    sim.forwarder._forwarders()
    lines = _dialog(sim, "C-BACK")
    assert [kind for kind, _text in lines][-3:] == ["ask_price", "quote", "offer"]
    assert lines[-1][1] == f"Моя ставка {ROUND_QUOTE + 160:,} ₽.".replace(",", "\u00a0")
