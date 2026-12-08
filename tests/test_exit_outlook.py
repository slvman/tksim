"""Ценность города выгрузки и поиск обратного груза для круга.

У каждого города есть ценность для ТК: сколько в среднем заработает машина, которая в нём
освободилась. Считается по средним ставкам ATI, числу грузов на направлениях и ₽/км ТК.
Прежде чем согласиться на прямой рейс, ТК смотрит ценность города выгрузки. Ниже нуля — ТК
сразу ищет обратный груз: как только рейс назначен, пишет экспедиторам запомненных грузов из
этого города. Экспедитор называет ставку на этот момент, и если она подходит, ТК сама
предлагает сделку.

Учёт ценности города (число схемы, во встроенной схеме 100 %): доля разницы «ценность города
выгрузки − ценность города, где машина стоит» входит в порог и ставку каждого плеча. Рейс
в город хуже нынешнего дорожает, рейс в город лучше — дешевеет и может быть ниже своей
себестоимости. Поправка — оценка, а не деньги: в ставку сделки, себестоимость и прибыль
она не входит.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import LOGIC_RUB_PER_KM
from test_carrier_algorithm import _envelopes, _relink, _use, _without_initiative
from test_phase1_sim import _cargo
from tksim.agents.carrier import RETURN_ASK_LIMIT
from tksim.agents.daily import scheme_outline
from tksim.agents.rules import (
    PositionLane,
    minimum_combined_rate,
    minimum_second_leg_rate,
    position_shift,
    position_table,
    position_values,
)
from tksim.algorithm import (
    DEFAULT_ALGORITHM,
    MAX_NODES,
    POSITION_SHARE_DEFAULT,
    VERSION,
    AlgorithmError,
    default_document,
    parse_algorithm,
    upgrade_document,
    upgrade_notes,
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


def _provider(
    scenario: Scenario, *, below: tuple[str, ...] = ("kzn",), origins: tuple[str, ...] | None = None
) -> FixtureRateProvider:
    """Средние ATI по всем направлениям: из городов ``below`` — 80 % себестоимости, из остальных — 130 %.

    С такими ставками ценность Казани (и Самары, если она в ``below``) для ТК1 ниже нуля,
    а Москвы — выше: Москва — источник грузов, Казань — тупик. ``origins`` оставляет средние
    только по направлениям из этих городов: у остальных городов оценки нет.
    """
    lanes = []
    for origin in scenario.cities:
        for dest in scenario.cities:
            if origin.sim_code == dest.sim_code:
                continue
            if origins is not None and origin.sim_code not in origins:
                continue
            km = scenario.lane(origin.sim_code, dest.sim_code).km
            per_km = LOGIC_RUB_PER_KM * (0.8 if origin.sim_code in below else 1.3)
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


# --- Ценность города ---


def _lane(weight: float, rate: float | None, loaded: float = 100_000, empty: float = 80_000) -> PositionLane:
    return PositionLane(weight=weight, rate=rate, loaded_cost=loaded, empty_cost=empty)


def test_position_values_on_two_cities() -> None:
    """Источник и тупик: из A грузов втрое больше, чем в A приходит; из B — втрое меньше.

    Горизонт 0,5. A: груз есть всегда, прибыль 50 000 + половина ценности B.
    B: груз достаётся одной машине из трёх (−40 000 + половина ценности A), остальные уезжают
    порожняком в A (−80 000 + половина ценности A). Решение: A = 22 222, B = −55 556.
    """
    lanes = {("a", "b"): _lane(3, 150_000), ("b", "a"): _lane(1, 60_000)}
    assert position_values(["a", "b"], lanes, horizon=0.5) == {"a": 22_222, "b": -55_556}
    # Груз, который хуже порожнего перегона, машина не берёт: ставка B → A ноль ничего не меняет
    # сверх порожнего пробега.
    worse = {("a", "b"): _lane(3, 150_000), ("b", "a"): _lane(1, 0)}
    values = position_values(["a", "b"], worse, horizon=0.5)
    # A = 50 000 + B/2, B = −80 000 + A/2: порожний перегон в A для всех машин.
    assert values == {"a": 13_333, "b": -73_333}


def test_position_values_without_averages_or_weights() -> None:
    # Средних нет вообще — оценки нет.
    assert position_values(["a", "b"], {("a", "b"): _lane(1, None), ("b", "a"): _lane(1, None)}) == {}
    # Город, из которого нет ни одной средней, в ответ не входит; остальные считаются.
    partial = position_values(["a", "b"], {("a", "b"): _lane(1, 150_000), ("b", "a"): _lane(1, None)}, horizon=0.5)
    assert set(partial) == {"a"}
    # Веса нет ни у одного направления — груз есть всегда, направления поровну.
    even = position_values(
        ["a", "b"], {("a", "b"): _lane(0, 120_000), ("b", "a"): _lane(0, 120_000)}, horizon=0.5
    )
    # Прибыль рейса 20 000 в обе стороны: ценность = 20 000 / (1 − 0,5).
    assert even == {"a": 40_000, "b": 40_000}


def test_position_table_keeps_the_number_of_a_city_without_its_own_estimate() -> None:
    """Город без своей средней ATI оценки не получает, но его число участвует в оценке соседей."""
    lanes = {("a", "b"): _lane(1, 150_000), ("b", "a"): _lane(1, None)}
    table = position_table(["a", "b"], lanes, horizon=0.5)
    assert table.rated == frozenset({"a"})
    assert set(table.values) == {"a", "b"}
    # Публичная оценка — та же, что и была: города без средней в ней нет.
    assert position_values(["a", "b"], lanes, horizon=0.5) == {"a": table.values["a"]}
    # A = 50 000 + B/2, B = −80 000 + A/2: из B машина только уезжает порожняком.
    assert table.values == {"a": 13_333, "b": -73_333}
    # Средних нет вообще — таблицы нет.
    empty = position_table(["a", "b"], {("a", "b"): _lane(1, None), ("b", "a"): _lane(1, None)})
    assert empty.values == {} and empty.rated == frozenset()


def test_position_shift_is_a_share_of_the_value_gap() -> None:
    assert position_shift(48_903, -20_371, 100) == -69_274
    assert position_shift(-20_371, 48_903, 100) == 69_274
    # Половина рубля — вверх.
    assert position_shift(0, 3, 50) == 2
    assert position_shift(48_903, -20_371, 0) == 0
    # Оценки нет хотя бы у одного города — поправки нет.
    assert position_shift(None, 100, 100) == 0 and position_shift(100, None, 100) == 0


def test_world_reads_the_value_from_ati_averages_and_cargo_flow(engine: WorldEngine) -> None:
    sim = WorldSim(engine, _provider(engine.scenario), seed=3)
    values = sim._position_values("ТК1")
    assert set(values) == {city.sim_code for city in engine.scenario.cities}
    assert values["kzn"] < 0 < values["msk"]
    assert sim._position_value("ТК1", "kzn") == values["kzn"]
    # Город, куда грузов приходит вчетверо больше, чем уходит, хуже города с теми же ставками.
    weight = sim.generator.directions.weight
    cities = [city.sim_code for city in engine.scenario.cities]
    out_krd = sum(weight("krd", dest) for dest in cities if dest != "krd")
    in_krd = sum(weight(origin, "krd") for origin in cities if origin != "krd")
    assert out_krd < in_krd and values["krd"] < values["msk"]
    # У экспедитора ₽/км нет: оценивать нечем.
    assert sim._position_value("Эксп1", "kzn") is None


def test_city_without_ati_averages_has_no_estimate(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    assert sim._position_value("ТК1", "kzn") is None
    # Сказать, что город убыточный, нечем: проверка схемы отвечает «да», поправки нет.
    cargo = _flat(engine.clock.now)
    assert sim.carrier._exit_pays("ТК1", cargo)
    assert sim.carrier._shift("ТК1", "msk", "kzn") == 0


def test_no_shift_when_one_end_of_the_leg_has_no_estimate(engine: WorldEngine) -> None:
    """Средние ATI есть только из Москвы: у Казани оценки нет, и поправки у плеча нет ни в одну сторону."""
    document = default_document()
    assert document["params"]["position_value_share_pct"] == POSITION_SHARE_DEFAULT
    _use(engine, "ТК1", document)
    sim = WorldSim(engine, _provider(engine.scenario, below=(), origins=("msk",)), seed=3)
    assert set(sim._position_values("ТК1")) == {"msk"}
    assert sim._position_value("ТК1", "kzn") is None
    assert sim.carrier._shift("ТК1", "msk", "kzn") == 0
    assert sim.carrier._shift("ТК1", "kzn", "msk") == 0
    assert sim.carrier._shift("ТК1", "kzn", "sam") == 0
    cargo = _flat(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    detail = sim.carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None and detail["rate_rub"] == 11_200 and "position_rub" not in detail
    assert sim.carrier._exit_pays("ТК1", cargo)


def test_committed_snapshot_marks_the_cities_trucks_get_stuck_in(tmp_path: Path) -> None:
    """Снимок ATI 2026-11-01 и ₽/км сценария: ценность ниже нуля у южных городов и Самары, Москва — лучший город.

    Во встроенной схеме ценность города считается по ожидаемой ставке ТК, но пока своих сделок
    нет, ожидаемая ставка — сама средняя ATI.
    """
    scenario = load_scenario()
    world = WorldEngine(scenario, seed=7, db_path=tmp_path / "sim.sqlite")
    try:
        sim = WorldSim(world, SnapshotRateProvider.from_path(SNAPSHOT), seed=7)
        for carrier in ("ТК1", "ТК2", "ТК3"):
            assert sim._company(carrier).flow.params.position_expected_rate is True
            assert sim._rate_factor(carrier) == 1
            values = sim._position_values(carrier)
            assert len(values) == 9
            losing = {city for city, value in values.items() if value < 0}
            assert {"sam", "vlg", "rnd", "krd"} <= losing
            assert max(values, key=lambda city: values[city]) == "msk"
            assert min(values, key=lambda city: values[city]) == "krd"
        # У ТК1 (75 ₽/км) таких городов ровно четыре; у ТК3 (79 ₽/км) к ним добавляется Казань.
        assert {city for city, value in sim._position_values("ТК1").items() if value < 0} == {
            "sam",
            "vlg",
            "rnd",
            "krd",
        }
        assert sim._position_values("ТК3")["kzn"] < 0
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


def test_file_with_the_exit_surcharge_gets_the_position_share() -> None:
    """Файл версии 9: «Надбавка за выезд» заменяется «Учётом ценности города», блоки те же."""
    old = default_document()
    del old["params"]["position_value_share_pct"]
    old["params"]["exit_loss_share_pct"] = 50.0
    old["version"] = 9
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    assert "exit_loss_share_pct" not in upgraded["params"]
    # Надбавка была включена — учёт получает встроенное значение: величины разные, число не переносится.
    assert upgraded["params"]["position_value_share_pct"] == POSITION_SHARE_DEFAULT
    assert upgraded["nodes"] == old["nodes"] and upgraded["edges"] == old["edges"]
    assert parse_algorithm(upgraded).params.position_value_share_pct == POSITION_SHARE_DEFAULT
    # Это смена стратегии, и чтение файла говорит о ней словами.
    notes = upgrade_notes(old)
    assert len(notes) == 1
    assert "«Надбавка за выезд» 50 % заменена на «Учёт ценности города» 100 %" in notes[0]
    assert "другая стратегия" in notes[0]
    # Исходный документ не тронут.
    assert old["params"]["exit_loss_share_pct"] == 50.0 and old["version"] == 9
    # Надбавку выключали — учёт остаётся выключенным.
    off = dict(old, params=dict(old["params"], exit_loss_share_pct=0))
    assert upgrade_document(off)["params"]["position_value_share_pct"] == 0
    assert "«Учёт ценности города» 0 %" in upgrade_notes(off)[0]
    # Файл без этого числа получает встроенное значение.
    plain = dict(old, params={key: value for key, value in old["params"].items() if key != "exit_loss_share_pct"})
    assert "position_value_share_pct" not in upgrade_document(plain)["params"]
    assert parse_algorithm(upgrade_document(plain)).params.position_value_share_pct == POSITION_SHARE_DEFAULT
    # Стратегию меняет только замена старого числа: файл без него и файл нынешней версии молчат.
    assert upgrade_notes(plain) == [] and upgrade_notes(default_document()) == []
    # Файл нынешней версии со старым числом не читается: поле неизвестно.
    current = default_document()
    current["params"]["exit_loss_share_pct"] = 50.0
    with pytest.raises(AlgorithmError, match="exit_loss_share_pct"):
        parse_algorithm(upgrade_document(current))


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
    # Восемнадцать блоков выезда и два — поиска продолжения для машины без рейса.
    assert len(upgraded["nodes"]) == MAX_NODES + 18 + 2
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

    ``share`` — учёт ценности города у ТК1. По умолчанию здесь 0: поиск обратного груза
    проверяется отдельно от поправки.
    """
    document = default_document() if document is None else document
    document["params"]["position_value_share_pct"] = share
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
    """Ценность Казани ниже нуля: рейс назначен — ТК сразу пишет экспедитору обратного груза."""
    sim = _world(engine)
    _far_return_cargo(sim)
    _own_cargo(sim)
    sim._settle()
    value = sim._position_value("ТК1", "kzn")
    assert value is not None and value < 0
    asks = _seeks(sim)
    assert len(asks) == 1
    ask = asks[0]
    assert ask["cargo_id"] == "C-BACK" and ask["with_cargo_id"] == "C-OWN" and ask["exit_city"] == "kzn"
    assert ask["exit_value_rub"] == value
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
    """Ценность города выгрузки не ниже нуля: обратный груз не ищется."""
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
    """Груз экспедитора в город с ценностью ниже нуля: проверка стоит перед «Подтвердить рейс»."""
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


def test_return_ask_limit_is_separate_from_the_idle_search(engine: WorldEngine) -> None:
    """Лимит обратных вопросов — число схемы. Поиск продолжения для простоя его не меняет."""
    document = default_document()
    document["params"]["return_ask_limit"] = 1
    sim = _world(engine, document)
    trip, plan = _booked_to_kazan(sim)
    now = engine.clock.now
    for index, minutes in enumerate((30, 10)):
        _remember(sim, _from_kazan(now - timedelta(minutes=minutes), f"C-K{index}"))
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    assert [ask["cargo_id"] for ask in _seeks(sim)] == ["C-K0"]
    seek = sim._company("ТК1").flow.node("idle_seek")
    assert seek is not None and seek.param("limit") == 3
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


# --- Учёт ценности города ---

# Порог прямого рейса Москва → Казань без поправки: себестоимость 10 000 ₽ и маржа выезда из дома 12 п.
DIRECT = 11_200


def _share(share: float, document: dict[str, Any] | None = None) -> dict[str, Any]:
    """Схема, где ТК закладывает в плечо эту долю разницы ценности городов."""
    document = default_document() if document is None else document
    document["params"]["position_value_share_pct"] = share
    return document


def _gap(sim: WorldSim, share: float = 100) -> int:
    """На сколько рейс Москва → Казань дороже из-за ценности городов: Казань хуже Москвы."""
    gap = -position_shift(sim._position_value("ТК1", "msk"), sim._position_value("ТК1", "kzn"), share)
    assert gap > 0
    return gap


def test_share_is_a_scheme_number_and_starts_on() -> None:
    assert POSITION_SHARE_DEFAULT == 100
    assert DEFAULT_ALGORITHM.params.position_value_share_pct == POSITION_SHARE_DEFAULT
    # Файл, сохранённый без этого числа, читается с тем же значением по умолчанию.
    old = default_document()
    del old["params"]["position_value_share_pct"]
    assert parse_algorithm(old) == DEFAULT_ALGORITHM
    # Ноль выключает поправку, отрицательной доля не бывает.
    assert parse_algorithm(_share(0)).params.position_value_share_pct == 0
    with pytest.raises(AlgorithmError, match="Учёт ценности города"):
        parse_algorithm(_share(-1))


def test_builtin_scheme_takes_the_whole_value_gap(engine: WorldEngine) -> None:
    """Встроенная схема без правок: в рейс заложена вся разница ценности городов."""
    sim = WorldSim(engine, _provider(engine.scenario), seed=3)
    gap = _gap(sim)
    cargo = _flat(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    assert sim.carrier._shift("ТК1", "msk", "kzn") == -gap
    detail = sim.carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None and detail["rate_rub"] == DIRECT + gap and detail["position_rub"] == -gap


def test_scheme_with_zero_share_takes_no_shift(engine: WorldEngine) -> None:
    """Доля 0: порог и ставка считаются только от себестоимости, поправки в ставке нет."""
    sim = _world(engine, share=0)
    cargo = _flat(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    assert sim.carrier._shift("ТК1", "msk", "kzn") == 0
    detail = sim.carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None and detail["rate_rub"] == DIRECT
    assert "position_rub" not in detail and "decision_rub" not in detail


def test_direct_rate_into_a_worse_city_carries_the_shift(engine: WorldEngine) -> None:
    """Половина разницы ценности Москвы и Казани входит в порог и в «Готов от» прямого рейса в Казань."""
    sim = _world(engine, share=50)
    surcharge = _gap(sim, 50)
    assert surcharge == _gap(sim) // 2 or surcharge == (_gap(sim) + 1) // 2
    assert sim.carrier._shift("ТК1", "msk", "kzn") == -surcharge
    cargo = _flat(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    detail = sim.carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None
    assert detail["rate_rub"] == DIRECT + surcharge and detail["position_rub"] == -surcharge
    # Деньги — рейс и маржа машины. Поправка стоит отдельно; оценка решения — ставка плюс поправка.
    assert detail["margin_rub"] == 1_200 and detail["margin_pct"] == 12
    assert detail["decision_rub"] == DIRECT == detail["loaded_cost_rub"] + detail["margin_rub"]
    assert sim.carrier._decide("ТК1", cargo, DIRECT + surcharge - 1)[0] == "low_rate"
    assert sim.carrier._decide("ТК1", cargo, DIRECT + surcharge)[0] is None
    sim._settle()
    assert _dialog(sim, "C-EXT")[1] == ("quote", f"Готов от {_money(DIRECT + surcharge)} ₽.")
    titles = [row["card_title"] for row in _cargo_messages(sim, "C-EXT")]
    breakdown = (
        f"(рейс {_money(10_000)} + маржа {_money(1_200)} (12%); "
        f"положение −{_money(surcharge)}, оценка {_money(DIRECT)}"
    )
    assert any(title.endswith(breakdown) for title in titles)


def test_rate_into_the_same_city_has_no_shift(engine: WorldEngine) -> None:
    """Машина возвращается туда же, где стоит: поправки нет, как бы далеко ни была погрузка."""
    sim = _world(engine, share=100)
    _far_return_cargo(sim)


def test_own_cargo_into_a_worse_city_waits_for_the_shift(engine: WorldEngine) -> None:
    """Свой груз в город хуже нынешнего едет, только когда цена покрыла и поправку."""
    sim = _world(engine, share=100)
    gap = _gap(sim)
    cargo = _own_cargo(sim)
    cargo.price_rub = float(DIRECT + gap - 1)
    sim._settle()
    assert sim.deals == {}
    cargo.price_rub += 1
    sim._settle()
    assert sim.deals["C-OWN"].kind == "own_fleet"
    # В сделке поправка записана отдельно от денег: рейс увёл машину в город хуже.
    deal = sim.deals["C-OWN"]
    assert deal.position_rub == -gap and deal.customer_price_rub == DIRECT + gap


def test_trip_out_of_a_worse_city_may_run_below_its_cost(engine: WorldEngine) -> None:
    """За рейсом в Казань плечо обратно в Москву дешевле на поправку — ниже своей себестоимости."""
    sim = _world(engine, share=100, below=("kzn", "sam"))
    gap = _gap(sim)
    trip = _own_cargo(sim)
    trip.price_rub = float(DIRECT + gap)
    sim._settle()
    assert sim.deals["C-OWN"].carrier_rate_rub == DIRECT + gap
    home = _back(engine.clock.now, price_rub=20_000)
    sim.add_cargo(home)
    # Без поправки второе плечо стоит 10 000 ₽ — свою себестоимость: так оно не хуже альтернатив.
    # Взятый рейс входит в круг без своей надбавки, новое плечо — со скидкой на ту же сумму.
    floor = 10_000 - gap
    assert floor < 10_000
    assert sim.carrier._shift("ТК1", "kzn", "msk") == gap
    assert sim.carrier._min_rate("ТК1", home) == floor
    assert sim.carrier._decide("ТК1", home, floor)[0] is None
    assert sim.carrier._decide("ТК1", home, floor - 1)[0] == "low_rate"
    # В Самару, которая ещё хуже Казани, скидки нет: рейс туда дороже.
    samara = _flat(engine.clock.now, cargo_id="C-SAM", origin="kzn", origin_city_id=80, dest="sam", dest_city_id=220)
    sim.add_cargo(samara)
    assert sim.carrier._shift("ТК1", "kzn", "sam") < 0
    assert sim.carrier._min_rate("ТК1", samara) > sim._trip_cost(samara, "ТК1", 0)


def test_without_the_share_the_next_trip_still_covers_its_cost(engine: WorldEngine) -> None:
    """Доля 0: поправки нет, второе плечо по-прежнему не ниже своей себестоимости."""
    sim = _world(engine)
    trip = _own_cargo(sim)
    trip.price_rub = float(DIRECT)
    sim._settle()
    home = _back(engine.clock.now, price_rub=20_000)
    sim.add_cargo(home)
    assert sim.carrier._shift("ТК1", "kzn", "msk") == 0
    assert sim.carrier._min_rate("ТК1", home) == 10_000


def test_round_back_to_the_same_city_holds_with_a_return_leg_below_cost(engine: WorldEngine, tmp_path: Path) -> None:
    """Круг Москва → Казань → Москва: поправки двух плеч гасят друг друга, порог круга тот же.

    Свой обратный груз за 9 500 ₽ ниже себестоимости 10 000 ₽. Без учёта ценности города
    он круг не держит. С учётом — держит: из Казани в Москву плечо стоит дороже на поправку.
    """
    back_price = 9_500
    for share in (0, 100):
        world = WorldEngine(engine.scenario, seed=7, db_path=tmp_path / f"share{share}.sqlite")
        try:
            sim = _world(world, share=share)
            now = world.clock.now
            own = _back(now, cargo_id="C-HOME", owner_company_id="ТК1", visibility=("ТК1",), price_rub=back_price)
            sim.add_cargo(own)
            cargo = _flat(now, price_rub=20_000)
            sim.add_cargo(cargo)
            named = sim.carrier._min_rate("ТК1", cargo)
            if share == 0:
                assert named == DIRECT
            else:
                gap = _gap(sim)
                # Ставка первого плеча: круг строго выше 5 % при обратном плече 9 500 ₽.
                circle = minimum_combined_rate(back_price, 10_000, 10_000)
                assert circle == 11_501
                assert named == circle and named < DIRECT + gap
        finally:
            world.close()


def test_shift_pays_for_a_return_cargo_below_its_cost(engine: WorldEngine) -> None:
    """Свой рейс в Казань с поправкой, обратный груз за 9 350 ₽ при себестоимости 10 000 ₽: груз берётся.

    Ставка 9 350 ₽ вместе с поправкой проходит порог машины и без круга: рейс из Казани в Москву
    выводит машину в город лучше. Поэтому он берётся одним рейсом, сразу за рейсом в Казань.
    """
    sim = _world(engine, share=100)
    gap = _gap(sim)
    _far_return_cargo(sim, price=11_000)
    trip = _own_cargo(sim)
    trip.price_rub = float(DIRECT + gap + 2_000)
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
    assert sim.plans["C-OWN"].unload_end <= sim.plans["C-BACK"].load_start
    assert sim.plans["C-BACK"].deadhead_km == 0
    assert there.pair_cargo_id is None and back.pair_cargo_id is None
    # Оба рейса вместе выше порога круга: поправки двух плеч гасят друг друга.
    assert there.carrier_rate_rub + back.carrier_rate_rub > 20_000 * 1.05
    # Поправки записаны в сделках отдельно от денег: рейс в Казань — минус, рейс обратно — плюс.
    assert there.position_rub == -gap and back.position_rub == gap


def test_shifts_cancel_on_a_closed_route_and_add_up_along_a_chain(engine: WorldEngine) -> None:
    """Сумма поправок цепочки — разница ценности конца и начала: остановки по пути её не меняют.

    У маршрута, который возвращает машину в исходный город, сумма поправок ноль.
    """
    sim = _world(engine, share=100)
    shift = sim.carrier._shift
    cities = [city.sim_code for city in engine.scenario.cities]
    for start in cities:
        assert shift("ТК1", start, start) == 0
        for stop in cities:
            assert shift("ТК1", start, stop) + shift("ТК1", stop, start) == 0
            for end in cities:
                assert shift("ТК1", start, stop) + shift("ТК1", stop, end) == shift("ТК1", start, end)
    # При дробной доле каждая поправка округляется сама: сумма расходится не больше чем на рубль.
    _use(engine, "ТК1", _share(50))
    for start in cities:
        for stop in cities:
            assert abs(shift("ТК1", start, stop) + shift("ТК1", stop, start)) <= 1


def test_named_rate_is_the_lowest_rate_the_carrier_accepts(engine: WorldEngine) -> None:
    """«Готов от X» и проверка принятия считают одно и то же: X проходит, X − 1 — нет.

    Прямой рейс в город хуже, прямой рейс в город лучше, ставка круга со своим обратным грузом
    и плечо за уже взятым рейсом.
    """
    sim = _world(engine, share=100)
    now = engine.clock.now
    worse = _flat(now, cargo_id="C-KZN", price_rub=40_000)
    # Нижний Новгород для ТК1 чуть лучше Москвы: ставка туда ниже порога на эту разницу.
    better = _flat(now, cargo_id="C-NN", dest="nnov", dest_city_id=135, price_rub=40_000)
    assert sim.carrier._shift("ТК1", "msk", "kzn") < 0 < sim.carrier._shift("ТК1", "msk", "nnov")
    for cargo in (worse, better):
        sim.add_cargo(cargo)
        detail = sim.carrier._min_rate_detail("ТК1", cargo)
        assert detail is not None and not detail["via_round"]
        named = detail["rate_rub"]
        assert named + detail.get("position_rub", 0) == detail["decision_rub"]
        assert sim.carrier._decide("ТК1", cargo, named)[0] is None
        assert sim.carrier._decide("ТК1", cargo, named - 1)[0] == "low_rate"
    # Круг: свой обратный груз из Казани держит ставку первого плеча ниже прямой.
    own = _back(now, cargo_id="C-HOME", owner_company_id="ТК1", visibility=("ТК1",), price_rub=9_500)
    sim.add_cargo(own)
    circle = sim.carrier._min_rate_detail("ТК1", worse)
    assert circle is not None and circle["via_round"]
    assert sim.carrier._decide("ТК1", worse, circle["rate_rub"])[0] is None
    assert sim.carrier._decide("ТК1", worse, circle["rate_rub"] - 1)[0] == "low_rate"


def test_shift_never_touches_the_money_of_a_deal(engine: WorldEngine, tmp_path: Path) -> None:
    """Поправка — оценка: ставка, себестоимость и прибыль сделки при доле 0 и 100 одни и те же."""
    rows: dict[int, list[tuple[object, ...]]] = {}
    positions: dict[int, int] = {}
    for share in (0, 100):
        world = WorldEngine(engine.scenario, seed=7, db_path=tmp_path / f"money{share}.sqlite")
        try:
            sim = _world(world, share=share)
            cargo = _own_cargo(sim)
            cargo.price_rub = 20_000.0
            sim._settle()
            deal = sim.deals["C-OWN"]
            positions[share] = deal.position_rub
            assert (deal.customer_price_rub, deal.carrier_rate_rub) == (20_000.0, 20_000.0)
            sim.run_until(world.clock.now + timedelta(days=4))
            assert sim.cargos["C-OWN"].state == "delivered"
            rows[share] = [
                (entry.company_id, entry.role, entry.revenue_rub, entry.cost_rub, entry.profit_rub, entry.cost_kind)
                for entry in sim.ledger
                if entry.cargo_id == "C-OWN"
            ]
            assert (deal.loaded_cost_rub, deal.empty_cost_rub) == (10_000, 0)
        finally:
            world.close()
    assert rows[0] == rows[100] == [("ТК1", "carrier", 20_000, 10_000, 10_000, "run_cost")]
    assert positions[0] == 0 and positions[100] < 0


def test_run_journal_names_the_strategy_change_of_an_old_scheme_file(tmp_path: Path) -> None:
    """Файл схем версии 9 с надбавкой: прогон стартует с учётом ценности города и говорит об этом в журнале."""
    from fastapi.testclient import TestClient

    from tksim.web.app import create_app

    old = default_document()
    del old["params"]["position_value_share_pct"]
    old["params"]["exit_loss_share_pct"] = 50.0
    old["version"] = 9
    path = tmp_path / "carrier_algorithms.json"
    text = json.dumps({"default": old, "companies": {}}, ensure_ascii=False)
    path.write_text(text, encoding="utf-8")
    app = create_app(db_path=tmp_path / "old.sqlite", seed=4, autostart=False, algorithm_path=path)
    with TestClient(app) as client:
        session = client.app.state.session
        assert session.sim._company("ТК1").flow.params.position_value_share_pct == POSITION_SHARE_DEFAULT
        notes = [row for row in session.journal if row["detail"].get("scheme_upgrade")]
        assert len(notes) == 1
        assert notes[0]["title"].startswith("Схема ТК «по умолчанию»: «Надбавка за выезд» 50 % заменена")
    # Чтение файл не переписывает: он остаётся прежней версии, пока схему не сохранят.
    assert path.read_text(encoding="utf-8") == text
    # Схемы нынешней версии отметок не дают.
    fresh = create_app(db_path=tmp_path / "new.sqlite", seed=4, autostart=False, algorithm_path=tmp_path / "none.json")
    with TestClient(fresh) as client:
        assert not [row for row in client.app.state.session.journal if row["detail"].get("scheme_upgrade")]


def test_shift_follows_the_current_share_of_the_scheme(engine: WorldEngine) -> None:
    """Поправка считается по числу схемы на момент решения, и у уже взятого рейса тоже."""
    sim = _world(engine, share=0)
    trip = _own_cargo(sim)
    trip.price_rub = float(DIRECT)
    sim._settle()
    assert sim.deals["C-OWN"].position_rub == 0
    home = _back(engine.clock.now, price_rub=20_000)
    sim.add_cargo(home)
    assert sim.carrier._min_rate("ТК1", home) == 10_000
    # Так число меняет и дневной агент: схема компании заменяется, пока рейс ещё идёт.
    _use(engine, "ТК1", _share(100))
    gap = _gap(sim)
    # Взятый рейс входит в круг дешевле на поправку, новое плечо — дороже на неё же.
    by_round = max(0, minimum_second_leg_rate(DIRECT - gap, 10_000, 10_000) - gap)
    # Прямая ставка той же машины: рейс домой 4 п. и 3 п. за рейс не домой, минус поправка.
    direct = 10_700 - gap
    assert sim.carrier._min_rate("ТК1", home) == min(by_round, direct)
    _use(engine, "ТК1", _share(0))
    assert sim.carrier._min_rate("ТК1", home) == 10_000


def test_search_skips_return_cargo_into_another_losing_city(engine: WorldEngine) -> None:
    """Обратный груз из Казани в Самару, ценность которой не выше Казани, ТК не ищет."""
    sim = _world(engine, below=("kzn", "sam"))
    trip, plan = _booked_to_kazan(sim)
    now = engine.clock.now
    _remember(sim, _flat(now, cargo_id="C-SAM", origin="kzn", origin_city_id=80, dest="sam", dest_city_id=220))
    _remember(sim, _from_kazan(now, "C-MSK"))
    assert sim.carrier._ask_return_cargo("ТК1", trip, plan) == 1
    assert [ask["cargo_id"] for ask in _seeks(sim)] == ["C-MSK"]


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
