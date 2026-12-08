"""Оценка маршрута целиком: результат на машино-день.

Поправка на ценность города не видит времени и порожнего пробега внутри маршрута: у круга,
который возвращает машину туда же, сумма поправок ноль, и пара с половиной пробега порожняком
проходит порог общей маржи. Поэтому круг оценивается целиком: ставки двух рейсов минус
себестоимость обоих гружёных плеч и обоих порожних подгонов, плюс поправка на ценность конечного
города, делённые на машино-дни — от момента, когда машина свободна, до конца выгрузки второго
рейса. Число схемы «Норма круга на машино-день» — сколько маршрут должен давать, чтобы ТК его
взяла. Из нескольких вариантов ТК берёт тот, что даёт больше на машино-день; при близком
результате — с меньшей долей порожнего пробега.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from test_carrier_algorithm import _envelopes, _use
from test_exit_outlook import _back, _dialog, _flat, _provider
from tksim.agents.rules import ROUTE_DAY_STEP, RouteScore, minimum_combined_rate, minimum_day_rate
from tksim.algorithm import (
    DEFAULT_ALGORITHM,
    ROUTE_DAY_MIN_DEFAULT,
    ROUTE_DAY_TIE_DEFAULT,
    ROUTE_DAY_WAIT_DEFAULT,
    VERSION,
    AlgorithmError,
    default_document,
    parse_algorithm,
    upgrade_document,
    upgrade_notes,
)
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.sim.types import _money
from tksim.web.feed import _rate_breakdown_note
from tksim.world.engine import Binding, WorldEngine

# Груз Москва → Казань и обратно: себестоимость каждого рейса ТК1 10 000 ₽.
# Прямая ставка из Москвы в Казань: маржа выезда из дома 12 п.
DIRECT = 11_200
# Свой обратный груз Казань → Москва за 14 000 ₽ держит круг при ставке первого плеча от 7 001 ₽:
# общая маржа пары строго выше 5 %.
BACK_PRICE = 14_000
BY_MARGIN = 7_001


@pytest.fixture
def engine(scenario, tmp_path: Path) -> WorldEngine:
    """Мир без потока новых грузов: есть только грузы теста."""
    quiet = replace(scenario, cargo=replace(scenario.cargo, carrier_per_day=0, forwarder_per_day=0, shared_per_day=0))
    world = WorldEngine(quiet, seed=7, db_path=tmp_path / "sim.sqlite")
    yield world
    world.close()


def _world(engine: WorldEngine, *, day_min: float = 0.0, share: float = 0.0) -> WorldSim:
    """Эксп1 торгуется только с ТК1, машины ТК1 дома в Москве. Учёт ценности города по умолчанию выключен."""
    document = default_document()
    document["params"]["position_value_share_pct"] = share
    document["params"]["route_day_min"] = day_min
    _use(engine, "ТК1", document, keep=("route_day_min",))
    sim = WorldSim(engine, _provider(engine.scenario, below=()), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    return sim


def _round(sim: WorldSim) -> tuple[Any, Any, float]:
    """Груз экспедитора Москва → Казань и свой обратный груз ТК1. Третье — машино-дни круга."""
    now = sim.engine.clock.now
    cargo = _flat(now, price_rub=20_000)
    own = _back(now, cargo_id="C-HOME", owner_company_id="ТК1", visibility=("ТК1",), price_rub=BACK_PRICE)
    sim.add_cargo(cargo)
    sim.add_cargo(own)
    truck = sim.engine.trucks["ТК1-1"]
    first = plan_trip(sim.engine, truck, cargo)
    assert first is not None
    second = sim.carrier._second_plan(truck, first, own)
    assert second is not None
    return cargo, own, (second.unload_end - now).total_seconds() / 86400


# --- Оценка ---


def test_route_score_counts_money_position_and_time() -> None:
    score = RouteScore(money_rub=20_000, position_rub=-5_000, days=2.5, empty_km=600, loaded_km=1_400)
    assert score.result_rub == 15_000 and score.day_rub == 6_000
    assert score.empty_share == 0.3
    # Ровно норма проходит, рублём больше — уже нет. Норма не больше нуля выключена.
    assert score.clears(6_000) and not score.clears(6_001)
    assert score.clears(0) and score.clears(-1)
    # Маршрут без длительности: весь результат — на машино-день, норму он проходит.
    instant = replace(score, days=0)
    assert instant.day_rub == 15_000 and instant.clears(1_000_000)
    assert RouteScore(0, 0, 1, 0, 0).empty_share == 0


def test_route_rank_prefers_more_per_day_then_less_empty() -> None:
    def rank(day_rub: float, empty_km: int, step: float = ROUTE_DAY_STEP) -> tuple[float, int]:
        return RouteScore(day_rub * 2, 0, 2, empty_km, 1_000 - empty_km).rank(step)

    assert ROUTE_DAY_STEP == 500
    # Основной критерий — результат на машино-день.
    assert rank(6_100, 500) < rank(5_400, 0)
    # В пределах одного шага маршруты равны, и выбирает доля порожнего пробега.
    assert rank(5_100, 100) < rank(5_400, 400)
    assert rank(5_100, 400) > rank(5_400, 100)
    # Разница в доле порожнего меньше пяти пунктов маршруты не различает.
    assert rank(5_100, 260) == rank(5_400, 257)
    # Убыточный маршрут стоит после безубыточного.
    assert rank(0, 900) < rank(-100, 0)
    # Шаг — допуск в ₽/машино-день. Уже 100 ₽ различают то, что шаг 500 считает равным.
    assert rank(5_100, 100, 100) > rank(5_400, 400, 100)
    # Ноль — результат точно: рубль важнее доли порожнего.
    assert rank(5_100, 0, 0) > rank(5_101, 900, 0)
    assert rank(5_100, 100, 0) < rank(5_100, 400, 0)


def test_minimum_day_rate_is_the_lowest_rate_that_meets_the_norm() -> None:
    # Плечо стоит 10 000, другое плечо приносит 4 000, маршрут длится 2,5 суток, норма 3 000 в день.
    rate = minimum_day_rate(10_000, 4_000, 2.5, 3_000)
    assert rate == 13_500

    def score(value: float) -> RouteScore:
        return RouteScore(money_rub=value - 10_000 + 4_000, position_rub=0, days=2.5, empty_km=0, loaded_km=1)

    assert score(rate).clears(3_000) and not score(rate - 1).clears(3_000)
    # Нормы нет — ограничения нет. Другое плечо уже покрывает норму — ставка не ниже нуля.
    assert minimum_day_rate(10_000, 4_000, 2.5, 0) == 0
    assert minimum_day_rate(10_000, 40_000, 2.5, 3_000) == 0


def test_carrier_scores_the_whole_route(engine: WorldEngine) -> None:
    """Деньги — без поправки, поправка — отдельно; пробеги и время — по обоим плечам."""
    sim = _world(engine, share=100)
    now = engine.clock.now
    out = _flat(now, price_rub=20_000)
    far = _flat(now, cargo_id="C-FAR", origin="nnov", origin_city_id=135, dest="msk", dest_city_id=3611)
    truck = engine.trucks["ТК1-1"]
    first = plan_trip(engine, truck, out)
    assert first is not None
    second = sim.carrier._second_plan(truck, first, far)
    assert second is not None and second.deadhead_km == engine.scenario.lane("kzn", "nnov").km
    cost_out = sim._trip_cost(out, "ТК1", first.deadhead_km)
    cost_far = sim._trip_cost(far, "ТК1", second.deadhead_km)
    assert cost_out is not None and cost_far is not None
    score = sim.carrier._route_score("ТК1", [(first, 12_000, cost_out), (second, 9_000, cost_far)], since=now)
    assert score.money_rub == 21_000 - cost_out - cost_far
    # Круг кончается там же, где машина стояла: поправки двух плеч гасят друг друга.
    assert score.position_rub == 0
    assert score.empty_km == second.deadhead_km and score.loaded_km == first.loaded_km + second.loaded_km
    assert score.days == pytest.approx((second.unload_end - now).total_seconds() / 86400)
    # Маршрут в один конец несёт поправку за конечный город.
    single = sim.carrier._route_score("ТК1", [(first, 12_000, cost_out)], since=now)
    assert single.position_rub == sim.carrier._shift("ТК1", "msk", "kzn") != 0


# --- Норма круга ---


def test_norm_is_a_scheme_number() -> None:
    document = default_document()
    document["params"]["route_day_min"] = 4_000
    assert parse_algorithm(document).params.route_day_min == 4_000
    # Файл, сохранённый без этого числа, читается со встроенным значением.
    old = default_document()
    builtin = old["params"].pop("route_day_min")
    assert parse_algorithm(old).params.route_day_min == builtin
    document["params"]["route_day_min"] = -1
    with pytest.raises(AlgorithmError, match="Норма круга на машино-день"):
        parse_algorithm(document)


def test_builtin_norm_is_on() -> None:
    """Встроенное значение — желаемое поведение: норма включена и снижается за простой."""
    params = DEFAULT_ALGORITHM.params
    assert params.route_day_min == ROUTE_DAY_MIN_DEFAULT == 5_000
    assert params.route_day_wait_hours == ROUTE_DAY_WAIT_DEFAULT == 20


def test_file_saved_before_the_norm_gets_it_and_says_so() -> None:
    """Файл версии 11 нормы не знал: при чтении она записывается явно, и журнал об этом говорит."""
    old = default_document()
    old["version"] = 11
    del old["params"]["route_day_min"], old["params"]["route_day_wait_hours"]
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    assert upgraded["params"]["route_day_min"] == ROUTE_DAY_MIN_DEFAULT
    assert upgraded["params"]["route_day_wait_hours"] == ROUTE_DAY_WAIT_DEFAULT
    assert upgraded["nodes"] == old["nodes"] and upgraded["edges"] == old["edges"]
    assert parse_algorithm(upgraded) == DEFAULT_ALGORITHM
    notes = upgrade_notes(old)
    assert len(notes) == 1
    assert "Добавлена «Норма круга на машино-день» 5000 ₽; за 20 рабочих часов простоя" in notes[0]
    assert "новое правило отбора" in notes[0] and "поставить норму 0" in notes[0]
    # Исходный документ не тронут.
    assert "route_day_min" not in old["params"] and old["version"] == 11
    # Норма, уже записанная в старый файл, остаётся как есть, и говорить не о чем.
    own = dict(old, params=dict(old["params"], route_day_min=0))
    assert upgrade_document(own)["params"]["route_day_min"] == 0
    assert upgrade_notes(own) == []
    # Файл вовсе без чисел читается со встроенными: норма появляется и там.
    bare = {key: value for key, value in old.items() if key != "params"}
    assert parse_algorithm(upgrade_document(bare)).params.route_day_min == ROUTE_DAY_MIN_DEFAULT
    assert any("«Норма круга на машино-день»" in note for note in upgrade_notes(bare))
    # Файл нынешней версии молчит.
    assert upgrade_notes(default_document()) == [] and upgrade_notes(upgraded) == []


def test_tie_step_is_the_company_ruble_band(engine: WorldEngine) -> None:
    """Допуск — число схемы в ₽/машино-день. Ноль сравнивает результат точно."""
    assert DEFAULT_ALGORITHM.params.route_day_tie_rub == ROUTE_DAY_TIE_DEFAULT == ROUTE_DAY_STEP == 500
    sim = _world(engine)
    tight = RouteScore(10_000, 0, 1, 100, 900)
    richer = RouteScore(10_400, 0, 1, 400, 600)
    # 400 ₽ внутри шага 500: меньше порожнего важнее.
    assert sim.carrier._route_rank("ТК1", tight) < sim.carrier._route_rank("ТК1", richer)
    document = default_document()
    document["params"]["route_day_tie_rub"] = 0
    _use(engine, "ТК1", document)
    assert sim.carrier._route_rank("ТК1", richer) < sim.carrier._route_rank("ТК1", tight)
    document["params"]["route_day_tie_rub"] = -1
    with pytest.raises(AlgorithmError, match="Допуск сравнения кругов"):
        parse_algorithm(document)


def test_file_saved_before_the_decision_knobs_keeps_the_old_behavior() -> None:
    """Файл версии 14 этих чисел не знал: при чтении они встают как прежний ход."""
    old = default_document()
    old["version"] = 14
    for key in ("route_day_tie_rub", "rival_edge_rub", "reply_reserve_min"):
        del old["params"][key]
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    assert upgraded["params"]["route_day_tie_rub"] == ROUTE_DAY_TIE_DEFAULT == ROUTE_DAY_STEP
    assert upgraded["params"]["rival_edge_rub"] == 0
    assert upgraded["params"]["reply_reserve_min"] == 0
    assert upgraded["nodes"] == old["nodes"] and upgraded["edges"] == old["edges"]
    assert parse_algorithm(upgraded) == DEFAULT_ALGORITHM
    assert upgrade_document(upgraded) is upgraded
    notes = upgrade_notes(old)
    assert len(notes) == 1
    assert "прежнее поведение" in notes[0] and "порог ставки" in notes[0]
    assert "«Допуск сравнения кругов» 500 ₽" in notes[0]
    assert "«Порог ждать другой диалог» 0 ₽" in notes[0]
    assert "«Запас до конца дня» 0 мин" in notes[0]
    assert old["version"] == 14 and "route_day_tie_rub" not in old["params"]
    # Свои числа старого файла остаются. Заметка — только о том, чего в файле не было.
    own = dict(old, params=dict(old["params"], route_day_tie_rub=0, rival_edge_rub=250))
    migrated = upgrade_document(own)
    assert migrated["params"]["route_day_tie_rub"] == 0
    assert migrated["params"]["rival_edge_rub"] == 250
    assert migrated["params"]["reply_reserve_min"] == 0
    own_notes = upgrade_notes(own)
    assert len(own_notes) == 1 and "«Запас до конца дня»" in own_notes[0]
    assert "Допуск сравнения кругов" not in own_notes[0]
    assert "Порог ждать другой диалог" not in own_notes[0]
    # Повторное чтение и файл нынешней версии ничего не дописывают.
    assert upgrade_document(migrated) is migrated
    current = default_document()
    del current["params"]["reply_reserve_min"]
    assert upgrade_document(current) is current and upgrade_notes(current) == []
    assert parse_algorithm(current).params.reply_reserve_min == 0


def test_without_the_norm_the_round_rate_follows_the_margin_rule(engine: WorldEngine) -> None:
    sim = _world(engine)
    cargo, _own, _days = _round(sim)
    assert minimum_combined_rate(BACK_PRICE, 10_000, 10_000) == BY_MARGIN
    assert sim.carrier._min_rate("ТК1", cargo) == BY_MARGIN
    assert sim.carrier._decide("ТК1", cargo, BY_MARGIN)[0] is None
    assert sim.carrier._decide("ТК1", cargo, BY_MARGIN - 1)[0] == "low_rate"


def test_norm_raises_the_round_rate_to_what_the_route_must_earn(engine: WorldEngine) -> None:
    """Круг длится больше двух суток. При ставке 7 001 ₽ он даёт 1 001 ₽ — меньше нормы 1 000 ₽ в день."""
    sim = _world(engine, day_min=1_000)
    cargo, _own, days = _round(sim)
    assert 2 < days < 3 and (BY_MARGIN + BACK_PRICE - 20_000) / days < 1_000
    need = minimum_day_rate(10_000, BACK_PRICE - 10_000, days, 1_000)
    assert BY_MARGIN < need < DIRECT
    detail = sim.carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None and detail["via_round"] and detail["rate_rub"] == need
    # Названная ставка — ровно та, с которой круг берётся.
    assert sim.carrier._decide("ТК1", cargo, need)[0] is None
    assert sim.carrier._decide("ТК1", cargo, need - 1)[0] == "low_rate"
    # Оценка маршрута при этой ставке идёт в конверте и в журнале карточки.
    assert detail["route_day_rub"] >= 1_000 and detail["route_empty_pct"] == 0
    assert detail["route_days"] == round(days, 1)
    note = _rate_breakdown_note({"type": "quote", **detail})
    assert note is not None
    assert note.endswith(
        f"; маршрут {str(detail['route_days']).replace('.', ',')} сут., "
        f"{_money(detail['route_day_rub'])} на машино-день, порожний 0%"
    )


def test_round_that_cannot_meet_the_norm_gives_way_to_the_direct_rate(engine: WorldEngine) -> None:
    """Норма 3 000 ₽ в день: круг был бы дороже прямого рейса, и ТК называет прямую ставку."""
    sim = _world(engine, day_min=3_000)
    cargo, _own, days = _round(sim)
    assert minimum_day_rate(10_000, BACK_PRICE - 10_000, days, 3_000) > DIRECT
    detail = sim.carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None and not detail["via_round"] and detail["rate_rub"] == DIRECT
    assert "route_day_rub" not in detail
    # Ставка, которая держалась только кругом, больше не проходит.
    assert sim.carrier._decide("ТК1", cargo, DIRECT - 1)[0] == "low_rate"
    assert sim.carrier._decide("ТК1", cargo, DIRECT)[0] is None


def test_norm_rejects_a_round_with_half_of_the_run_empty(engine: WorldEngine) -> None:
    """Круг Москва → Казань, порожняком в Нижний, оттуда в Москву: маржу пары он проходит, норму — нет."""
    sim = _world(engine)
    now = engine.clock.now
    out = _flat(now, price_rub=20_000)
    far = _flat(
        now,
        cargo_id="C-FAR",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        origin="nnov",
        origin_city_id=135,
        dest="msk",
        dest_city_id=3611,
        price_rub=16_000,
    )
    sim.add_cargo(out)
    sim.add_cargo(far)
    truck = engine.trucks["ТК1-1"]
    first = plan_trip(engine, truck, out)
    assert first is not None
    second = sim.carrier._second_plan(truck, first, far)
    assert second is not None
    cost_out = sim._trip_cost(out, "ТК1", first.deadhead_km)
    cost_far = sim._trip_cost(far, "ТК1", second.deadhead_km)
    assert cost_out is not None and cost_far is not None
    rate = minimum_combined_rate(16_000, cost_out, cost_far)
    assert rate < DIRECT
    score = sim.carrier._route_score("ТК1", [(first, rate, cost_out), (second, 16_000, cost_far)], since=now)
    assert score.empty_share > 0.2 and 0 < score.day_rub < 500
    # Без нормы круг берётся по правилу общей маржи.
    assert sim.carrier._round_pair("ТК1", out, rate, truck, first)
    assert sim.carrier._min_rate("ТК1", out) == rate
    # С нормой 500 ₽ в день та же ставка круг не держит: ТК называет больше.
    document = default_document()
    document["params"]["position_value_share_pct"] = 0.0
    document["params"]["route_day_min"] = 500
    _use(engine, "ТК1", document, keep=("route_day_min",))
    assert not sim.carrier._round_pair("ТК1", out, rate, truck, first)
    raised = sim.carrier._min_rate("ТК1", out)
    assert rate < raised <= DIRECT
    assert sim.carrier._decide("ТК1", out, raised)[0] is None
    assert sim.carrier._decide("ТК1", out, raised - 1)[0] == "low_rate"


def test_norm_applies_when_a_pair_is_closed_from_memory(engine: WorldEngine) -> None:
    """Свой груз Москва → Казань и запомненный обратный: пара даёт 2 500 ₽ за круг."""
    sim = _world(engine)
    now = engine.clock.now
    own = _flat(now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",), price_rub=12_000)
    back = _back(now, price_rub=12_353)
    sim.add_cargo(own)
    sim.add_cargo(back)
    planned = sim.carrier._plan_memory_pair("ТК1", own, 12_000, back, 10_500, truck_id="ТК1-1", memory_first=False)
    assert planned is not None
    first, second, score = planned
    assert (first.cargo_id, second.cargo_id) == ("C-OWN", "C-BACK")
    assert score.money_rub == 2_500 and score.empty_km == 0
    day = score.day_rub
    assert 900 < day < 1_200
    for day_min, taken in ((int(day), True), (int(day) + 1, False)):
        document = default_document()
        document["params"]["position_value_share_pct"] = 0.0
        document["params"]["route_day_min"] = day_min
        _use(engine, "ТК1", document, keep=("route_day_min",))
        again = sim.carrier._plan_memory_pair("ТК1", own, 12_000, back, 10_500, truck_id="ТК1-1", memory_first=False)
        assert (again is not None) is taken


def test_round_quote_goes_to_the_forwarder_with_the_route_estimate(engine: WorldEngine) -> None:
    sim = _world(engine, day_min=1_000)
    cargo, _own, _days = _round(sim)
    sim._settle()
    quote = _envelopes(sim, "quote")[0]
    assert quote["via_round"] is True and quote["rate_rub"] == sim.carrier._min_rate("ТК1", cargo)
    assert {"route_day_rub", "route_days", "route_empty_pct"} <= set(quote)
    assert _dialog(sim, "C-EXT")[1] == ("quote", f"Готов от {_money(quote['rate_rub'])} ₽.")


def test_norm_fades_while_the_truck_waits(engine: WorldEngine) -> None:
    """Ожидание — тоже выбор: за десять рабочих часов простоя норма круга снижается до нуля."""
    document = default_document()
    document["params"].update(position_value_share_pct=0.0, route_day_min=3_000, route_day_wait_hours=10)
    _use(engine, "ТК1", document, keep=("route_day_min",))
    sim = WorldSim(engine, _provider(engine.scenario, below=()), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    truck = engine.trucks["ТК1-1"]
    cargo, _own, _days = _round(sim)
    # Машина только что свободна: норма полная, круг дороже прямого рейса.
    assert sim.carrier._day_min("ТК1", truck) == 3_000
    assert sim.carrier._min_rate("ТК1", cargo) == DIRECT
    # Простояла пять рабочих часов: норма вдвое ниже, ставка круга уже ниже прямой.
    # Часы идут без ходов агентов: иначе экспедитор успел бы договориться о грузе.
    engine.advance_to(engine.clock.now + timedelta(hours=5))
    assert sim.carrier._day_min("ТК1", truck) == pytest.approx(1_500)
    half = sim.carrier._min_rate_detail("ТК1", cargo)
    assert half is not None and half["via_round"] and BY_MARGIN < half["rate_rub"] < DIRECT
    # Простояла рабочий день: нормы нет, круг берётся по правилу общей маржи.
    engine.advance_to(engine.clock.now + timedelta(days=1))
    assert sim.carrier._day_min("ТК1", truck) == 0
    faded = sim.carrier._min_rate_detail("ТК1", cargo)
    assert faded is not None and faded["via_round"]
    assert faded["rate_rub"] == minimum_combined_rate(BACK_PRICE, 10_000, 10_000) == BY_MARGIN
    # Машина в рейсе простоя не копит: у неё норма полная.
    busy = engine.trucks["ТК1-2"]
    now = engine.clock.now
    busy.bindings.append(Binding("C-BUSY", "msk", "kzn", now, now + timedelta(hours=20)))
    assert sim.carrier._day_min("ТК1", busy) == 3_000
    # Срок ноль — норма от простоя не зависит.
    document["params"]["route_day_wait_hours"] = 0
    _use(engine, "ТК1", document, keep=("route_day_min",))
    assert sim.carrier._day_min("ТК1", truck) == 3_000
