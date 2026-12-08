"""Поправка на скопление машин: стоимость ожидания груза в городе.

Ценность города одна и та же для первой машины и для десятой, а груз десятой достанется нескоро.
ТК считает, сколько рабочих дней машина прождёт груз в городе на момент, когда там окажется:
перед ней — свои машины без следующего рейса, им достаются грузы, которые ТК уже знает, и новые
в темпе своих сделок ТК. Дни × «Стоимость суток ожидания» (число схемы) вычитаются из ценности
города, но не больше разницы с «уехать порожняком сразу». Поправка — оценка, а не деньги.

ТК пользуется только тем, что видит сама: своими машинами, своими сделками, грузами, о которых
узнала, и публичной статистикой направлений. Настроек генератора грузов, чужих парков и того,
забрал ли чужой груз кто-то другой, она не знает.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from test_carrier_algorithm import _use
from test_exit_outlook import _back, _flat, _lane, _own_cargo, _provider
from tksim.agents.carrier import RETURN_ASK_LIMIT, WAIT_MIN_DEALS, RememberedOffer
from tksim.agents.rules import (
    WAIT_PATIENCE_DAYS,
    expected_wait_days,
    position_tables,
    position_values,
    wait_cost,
)
from tksim.algorithm import (
    DEFAULT_ALGORITHM,
    RETURN_ASK_DEFAULT,
    VERSION,
    WAIT_DAY_COST_DEFAULT,
    AlgorithmError,
    default_document,
    parse_algorithm,
    upgrade_document,
    upgrade_notes,
)
from tksim.money import rubles
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.sim.types import Booking
from tksim.world.engine import Binding, WorldEngine

# Стоимость суток ожидания в тестах: условная экономика, ценность городов — тысячи рублей.
DAY_COST = 1_000.0


# Опыт ТК1 в тестах: 40 сделок за два рабочих дня — двадцать грузов в день.
DEALS = 40
DAYS = 2


def _world(engine: WorldEngine, *, day_cost: float = DAY_COST, share: float = 100.0, deals: int = DEALS) -> WorldSim:
    """Эксп1 торгуется только с ТК1, пять машин ТК1 стоят дома, в Москве.

    Прогон идёт третий рабочий день, за два прошедших у ТК1 ``deals`` сделок: по ним она судит о потоке.
    """
    _scheme(engine, day_cost=day_cost, share=share)
    engine.advance_to(engine.clock.start + timedelta(days=DAYS))
    sim = WorldSim(engine, _provider(engine.scenario), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    sim._carrier_deals["ТК1"] = deals
    return sim


def _scheme(engine: WorldEngine, *, day_cost: float = DAY_COST, share: float = 100.0) -> None:
    """Схема ТК1 с этими числами. Так число меняют и по ходу прогона: симуляция та же."""
    document = default_document()
    document["params"].update(position_value_share_pct=share, wait_day_cost=day_cost)
    _use(engine, "ТК1", document, keep=("wait_day_cost",))


def _expected(sim: WorldSim, city: str, queue: float, supply: float = 0.0, lead: float = 0.0) -> int:
    flow = sim.carrier._cargo_flow("ТК1", city)
    assert flow is not None
    days = expected_wait_days(queue, supply, flow, lead)
    return wait_cost(days, DAY_COST, sim._wait_limit("ТК1", city))


# --- Чистые функции ---


def test_wait_is_the_time_until_the_cargo_for_this_truck_appears() -> None:
    # Груз для машины уже есть: ждать не нужно.
    assert expected_wait_days(queue=0, supply_now=1, flow_per_day=2, lead_days=0) == 0
    assert expected_wait_days(queue=2, supply_now=3, flow_per_day=0, lead_days=0) == 0
    # Одна машина, грузов нет: в среднем полдня при двух грузах в день.
    assert expected_wait_days(queue=0, supply_now=0, flow_per_day=2, lead_days=0) == 0.5
    # Перед ней три машины и один готовый груз: ей нужен третий новый.
    assert expected_wait_days(queue=3, supply_now=1, flow_per_day=2, lead_days=0) == 1.5
    # Пока машина едет, очередь расходится: дорога вычитается из ожидания очереди.
    assert expected_wait_days(queue=3, supply_now=1, flow_per_day=2, lead_days=0.5) == 1.0
    assert expected_wait_days(queue=3, supply_now=1, flow_per_day=2, lead_days=1) == 0.5
    # Свой груз дорога не приближает: тот, что появится раньше машины, заберут другие.
    assert expected_wait_days(queue=3, supply_now=1, flow_per_day=2, lead_days=4) == 0.5
    assert expected_wait_days(queue=0, supply_now=0, flow_per_day=2, lead_days=4) == 0.5
    # Потока нет, а груза не хватает: ждать нечего.
    assert expected_wait_days(queue=0, supply_now=0, flow_per_day=0, lead_days=0) == math.inf
    # Доля груза, который ТК делит с рынком, тоже сокращает ожидание.
    assert expected_wait_days(queue=0, supply_now=0.5, flow_per_day=1, lead_days=0) == 0.5


def test_wait_cost_is_days_times_the_day_cost_up_to_the_limit() -> None:
    assert WAIT_PATIENCE_DAYS == 6
    assert wait_cost(2, 5_000, 30_000) == 10_000
    # Потолок — машина прождала дни терпения и уехала порожняком: эти дни плюс разница с запасным ходом.
    assert wait_cost(10, 5_000, 6_000) == 6 * 5_000 + 6_000
    assert wait_cost(math.inf, 5_000, 6_000) == 36_000
    # В городе-тупике разница почти ноль, но очередь всё равно стоит дней ожидания.
    assert wait_cost(2, 5_000, 0) == 10_000
    assert wait_cost(10, 5_000, 0) == 30_000
    # Без дней терпения потолок — одна разница: так считалось бы, уезжай машина в ту же минуту.
    assert wait_cost(2, 5_000, 6_000, patience_days=0) == 6_000
    # Стоимость суток ноль или ждать не приходится — ноль.
    assert wait_cost(2, 0, 6_000) == 0
    assert wait_cost(0, 5_000, 6_000) == 0


def test_fallback_move_is_never_above_the_city_value() -> None:
    """Запасной ход — уехать порожняком сразу; ценность города не ниже него."""
    lanes = {
        ("a", "b"): _lane(10, 130_000),
        ("b", "a"): _lane(2, 70_000),
        ("a", "c"): _lane(5, 120_000),
        ("c", "a"): _lane(5, 110_000),
        ("b", "c"): _lane(1, 90_000),
        ("c", "b"): _lane(3, 105_000),
    }
    values, aways = position_tables(["a", "b", "c"], lanes)
    assert values == position_values(["a", "b", "c"], lanes)
    assert set(aways) == set(values) == {"a", "b", "c"}
    assert all(aways[city] <= values[city] for city in values)
    # В городе, откуда груза хватает не всем, машина чаще уезжает порожняком: запас меньше.
    assert values["b"] - aways["b"] < values["a"] - aways["a"]
    # Средних нет — нет и таблиц.
    assert position_tables(["a", "b"], {("a", "b"): _lane(1, None)}) == ({}, {})


# --- Что знает прогон ---


def test_world_knows_the_wait_limit_and_the_public_share_of_a_city(engine: WorldEngine) -> None:
    sim = _world(engine)
    values, aways = sim._position_tables("ТК1")
    for city in values:
        assert sim._wait_limit("ТК1", city) == values[city] - aways[city] >= 0
    assert sim._wait_limit("ТК1", "nowhere") == 0
    # Доля города — публичная статистика направлений: сколько грузов уходит из него среди всех.
    directions = sim.generator.directions
    total = sum(directions.weights)
    out = sum(w for (origin, _dest), w in zip(directions.pairs, directions.weights, strict=True) if origin == "msk")
    assert sim._city_share("msk") == pytest.approx(out / total)
    assert sim._city_share("msk") > sim._city_share("krd") > 0
    assert sim._city_share("nowhere") == 0
    cities = [city.sim_code for city in engine.scenario.cities]
    assert sum(sim._city_share(city) for city in cities) == pytest.approx(1)


def test_carrier_judges_the_cargo_flow_by_its_own_deals(engine: WorldEngine) -> None:
    """Поток — темп своих сделок ТК, разложенный по городам статистикой направлений."""
    sim = _world(engine)
    flow = sim.carrier._cargo_flow
    assert flow("ТК1", "msk") == pytest.approx(DEALS / DAYS * sim._city_share("msk"))
    assert flow("ТК1", "nowhere") == 0
    # Вдвое больше сделок за то же время — вдвое больше грузов ТК ждёт себе.
    sim._carrier_deals["ТК1"] = 2 * DEALS
    assert flow("ТК1", "msk") == pytest.approx(DEALS * sim._city_share("msk"))
    # Настройки появления грузов и чужие парки ТК не видит: от них оценка не зависит.
    cargo = engine.scenario.cargo
    engine.scenario = replace(engine.scenario, cargo=replace(cargo, carrier_per_day=0, forwarder_per_day=50))
    assert flow("ТК1", "msk") == pytest.approx(DEALS * sim._city_share("msk"))
    # Своих сделок мало — судить не по чему: оценки нет, и ожидание ничего не стоит.
    sim._carrier_deals["ТК1"] = WAIT_MIN_DEALS - 1
    assert flow("ТК1", "msk") is None
    truck = sim._company_trucks("ТК1")[0]
    assert sim.carrier._wait_cost("ТК1", "msk", engine.clock.now, truck.truck_id) == 0
    sim._carrier_deals["ТК1"] = WAIT_MIN_DEALS
    assert flow("ТК1", "msk") is not None
    # У другой ТК свой опыт.
    assert flow("ТК2", "msk") is None


def test_deal_pace_window_counts_only_recent_deals(engine: WorldEngine) -> None:
    """Окно в рабочие дни берёт недавние сделки. Ноль — темп с начала прогона."""
    from tksim.sim.types import Deal

    sim = _world(engine)
    start = engine.clock.start
    now = engine.clock.now
    assert (now - start).days == DAYS
    # Счётчик с начала прогона — 40 сделок. В окне одного дня лежат только десять свежих.
    sim._carrier_deals["ТК1"] = DEALS

    def deal(cargo_id: str, when: datetime) -> None:
        sim.deals[cargo_id] = Deal(
            deal_id=cargo_id,
            cargo_id=cargo_id,
            kind="carriage",
            customer_id="Эксп1",
            carrier_id="ТК1",
            truck_id="ТК1-1",
            offer_id=None,
            customer_price_rub=10_000,
            carrier_rate_rub=10_000,
            vat_basis="without_vat",
            created_at=when,
        )

    for index in range(10):
        deal(f"C-NEW-{index}", now - timedelta(hours=index))
    for index in range(30):
        deal(f"C-OLD-{index}", start + timedelta(hours=1))
    document = default_document()
    document["params"].update(position_value_share_pct=100.0, wait_day_cost=DAY_COST, deal_pace_days=1)
    _use(engine, "ТК1", document, keep=("wait_day_cost",))
    share = sim._city_share("msk")
    assert sim.carrier._cargo_flow("ТК1", "msk") == pytest.approx(10 / 1 * share)
    # Ноль снова считает все сделки с начала прогона, не штампы.
    document["params"]["deal_pace_days"] = 0
    _use(engine, "ТК1", document, keep=("wait_day_cost",))
    assert sim.carrier._cargo_flow("ТК1", "msk") == pytest.approx(DEALS / DAYS * share)


def test_file_saved_before_the_search_knobs_keeps_the_old_behavior() -> None:
    """Файл версии 15 этих чисел не знал: при чтении они встают как прежний поиск."""
    old = default_document()
    old["version"] = 15
    for key in ("return_ask_limit", "search_empty_km", "deal_pace_days"):
        del old["params"][key]
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    assert upgraded["params"]["return_ask_limit"] == RETURN_ASK_DEFAULT == RETURN_ASK_LIMIT == 3
    assert upgraded["params"]["search_empty_km"] == 0
    assert upgraded["params"]["deal_pace_days"] == 0
    assert upgraded["nodes"] == old["nodes"] and upgraded["edges"] == old["edges"]
    assert parse_algorithm(upgraded) == DEFAULT_ALGORITHM
    assert upgrade_document(upgraded) is upgraded
    notes = upgrade_notes(old)
    assert len(notes) == 1
    assert "прежнее поведение" in notes[0]
    assert "«Вопросов об обратном грузе» 3" in notes[0]
    assert "0 км" in notes[0] and "0 суток" in notes[0]
    own = dict(old, params=dict(old["params"], return_ask_limit=1, search_empty_km=400))
    migrated = upgrade_document(own)
    assert migrated["params"]["return_ask_limit"] == 1
    assert migrated["params"]["search_empty_km"] == 400
    assert migrated["params"]["deal_pace_days"] == 0
    own_notes = upgrade_notes(own)
    assert len(own_notes) == 1 and "Окно темпа своих сделок" in own_notes[0]
    assert "Вопросов об обратном грузе" not in own_notes[0]


# --- Очередь своих машин ---


def test_queue_of_own_trucks_makes_the_city_cost_more_to_wait_in(engine: WorldEngine) -> None:
    sim = _world(engine)
    now = engine.clock.now
    first, second, *_rest = sim._company_trucks("ТК1")
    wait = sim.carrier._wait_cost
    # Пять машин стоят в Москве: перед каждой — четыре другие.
    assert wait("ТК1", "msk", now, first.truck_id) == _expected(sim, "msk", queue=4) > 0
    # В Казани своих машин нет: ждать только первый груз.
    assert wait("ТК1", "kzn", now, first.truck_id) == _expected(sim, "kzn", queue=0)
    # У машины с рейсом выезд обеспечен: в московской очереди её больше нет.
    second.bindings.append(Binding("C-OUT", "msk", "kzn", now, now + timedelta(hours=20)))
    assert wait("ТК1", "msk", now, first.truck_id) == _expected(sim, "msk", queue=3)
    # Зато в Казани она окажется без следующего рейса: кто приедет после неё, встанет за ней.
    later = now + timedelta(hours=30)
    lead = sim._elapsed(now, later) / engine.scenario.day_seconds
    assert wait("ТК1", "kzn", later, first.truck_id) == _expected(sim, "kzn", queue=1, lead=lead)
    # А кто приедет раньше неё — нет.
    sooner = now + timedelta(hours=5)
    lead = sim._elapsed(now, sooner) / engine.scenario.day_seconds
    assert wait("ТК1", "kzn", sooner, first.truck_id) == _expected(sim, "kzn", queue=0, lead=lead)
    # Сама себе машина не очередь.
    assert wait("ТК1", "kzn", later, second.truck_id) == _expected(sim, "kzn", queue=0, lead=1.6)


def test_known_cargo_shortens_the_wait(engine: WorldEngine) -> None:
    sim = _world(engine)
    now = engine.clock.now
    truck = sim._company_trucks("ТК1")[0]
    wait = sim.carrier._wait_cost
    # ТК1 раньше узнала о 118 грузах; с двумя из этого теста — 120, досталась ей треть.
    sim.carrier._seen_cargos["ТК1"] = {f"C-OLD-{index}" for index in range(118)}
    # Свой груз из Москвы достаётся ТК целиком.
    own = _flat(now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",))
    sim.add_cargo(own)
    assert wait("ТК1", "msk", now, truck.truck_id) == _expected(sim, "msk", queue=4, supply=1)
    # Груз экспедитора, о котором ТК не знает, не считается.
    theirs = _flat(now, cargo_id="C-EXP")
    sim.add_cargo(theirs)
    assert wait("ТК1", "msk", now, truck.truck_id) == _expected(sim, "msk", queue=4, supply=1)
    # Запомненный груз экспедитора видят и другие ТК: он входит с весом «сделки / увиденные грузы».
    sim.carrier.memory.setdefault("ТК1", {})["C-EXP"] = RememberedOffer("C-EXP", "Эксп1", "o-1", None, None, 1)
    assert sim.carrier._wait_supply("ТК1")["msk"]
    share = sim.carrier._win_share("ТК1")
    assert share == pytest.approx(DEALS / 120)
    assert wait("ТК1", "msk", now, truck.truck_id) == _expected(sim, "msk", queue=4, supply=1 + share)
    # Груз, который не доживёт до приезда машины, ей не достанется.
    late = now + timedelta(days=30)
    lead = sim._elapsed(now, late) / engine.scenario.day_seconds
    assert wait("ТК1", "msk", late, truck.truck_id) == _expected(sim, "msk", queue=4, lead=lead)
    # Свой груз взяли: ТК видит это сама, из запаса он уходит.
    own.state = "assigned"
    engine.advance_to(now + timedelta(minutes=1))
    now = engine.clock.now
    assert wait("ТК1", "msk", now, truck.truck_id) == _expected(sim, "msk", queue=4, supply=share)
    # Груз экспедитора забрала другая ТК. Этой ТК об этом не сообщали: для неё он ещё доступен.
    theirs.state = "assigned"
    engine.advance_to(now + timedelta(minutes=1))
    now = engine.clock.now
    assert wait("ТК1", "msk", now, truck.truck_id) == _expected(sim, "msk", queue=4, supply=share)


def test_win_share_is_the_carriers_own_record(engine: WorldEngine) -> None:
    sim = _world(engine)
    # Ни одного увиденного груза — судить не по чему.
    assert sim.carrier._win_share("ТК1") == 0
    sim.carrier._seen_cargos["ТК1"] = {f"C-{index}" for index in range(160)}
    assert sim.carrier._win_share("ТК1") == pytest.approx(DEALS / 160)
    # Больше единицы доля не бывает.
    sim.carrier._seen_cargos["ТК1"] = {"C-1"}
    assert sim.carrier._win_share("ТК1") == 1


def test_zero_day_cost_or_a_city_without_an_estimate_costs_nothing(engine: WorldEngine) -> None:
    sim = _world(engine, day_cost=0)
    now = engine.clock.now
    truck = sim._company_trucks("ТК1")[0]
    assert sim.carrier._wait_cost("ТК1", "msk", now, truck.truck_id) == 0
    assert sim.carrier._wait_gain_limit("ТК1", "msk") == 0
    _scheme(engine)
    assert sim.carrier._wait_cost("ТК1", "msk", now, truck.truck_id) > 0
    assert sim.carrier._wait_cost("ТК1", "nowhere", now, truck.truck_id) == 0
    # Оценки нет хотя бы у одного конца плеча — нет и поправки на ожидание.
    cargo = _flat(now, cargo_id="C-KZN")
    sim.add_cargo(cargo)
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None and sim.carrier._wait_shift("ТК1", plan) != 0
    # Средние ATI остались только из Москвы: у Казани оценки больше нет.
    sim.provider = _provider(engine.scenario, origins=("msk",))
    sim._position_lanes = None
    sim._position_cache.clear()
    assert sim._position_value("ТК1", "kzn") is None
    assert sim.carrier._wait_shift("ТК1", plan) == sim.carrier._leg_shift("ТК1", plan) == 0


# --- Поправка плеча ---


def test_leg_shift_adds_the_wait_at_both_ends_to_the_value_gap(engine: WorldEngine) -> None:
    sim = _world(engine)
    now = engine.clock.now
    truck = sim._company_trucks("ТК1")[0]
    cargo = _flat(now, cargo_id="C-KZN", price_rub=40_000)
    sim.add_cargo(cargo)
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    carrier = sim.carrier
    leave = carrier._wait_cost("ТК1", "msk", plan.depart_at, truck.truck_id)
    arrive = carrier._wait_cost("ТК1", "kzn", plan.unload_end, truck.truck_id)
    # Машина уезжает из московской очереди: рейс для неё дешевле на стоимость этого ожидания.
    assert leave == _expected(sim, "msk", queue=4) > arrive
    assert carrier._wait_shift("ТК1", plan) == leave - arrive
    assert carrier._leg_shift("ТК1", plan) == carrier._shift("ТК1", "msk", "kzn") + leave - arrive
    # Доля у ожидания та же, что у ценности города.
    _scheme(engine, share=50)
    assert carrier._wait_shift("ТК1", plan) == rubles((leave - arrive) / 2)
    # Стоимость суток ноль — поправка плеча прежняя, только разница ценности городов.
    _scheme(engine, day_cost=0)
    assert carrier._wait_shift("ТК1", plan) == 0
    assert carrier._leg_shift("ТК1", plan) == carrier._shift("ТК1", "msk", "kzn")
    # Доля ноль выключает и ожидание.
    _scheme(engine, share=0)
    assert carrier._leg_shift("ТК1", plan) == 0


@pytest.mark.parametrize("share", [100.0, 50.0])
def test_return_to_start_city_accounts_for_wait_at_different_times(engine: WorldEngine, share: float) -> None:
    """Порожняя подача за обратным грузом меняет ожидание даже при возвращении в тот же город."""
    sim = _world(engine, share=share)
    truck = sim._company_trucks("ТК1")[0]
    cargo = _back(engine.clock.now)
    sim.add_cargo(cargo)
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None and plan.deadhead_km > 0
    assert plan.origin_city == plan.dest_city == "msk"
    carrier = sim.carrier
    leave = carrier._wait_cost("ТК1", "msk", plan.depart_at, truck.truck_id)
    back = carrier._wait_cost("ТК1", "msk", plan.unload_end, truck.truck_id)
    # За время пути московская очередь успевает сократиться.
    assert leave > back > 0
    shift = rubles((leave - back) * share / 100)
    assert carrier._wait_shift("ТК1", plan) == shift
    assert carrier._leg_shift("ТК1", plan) == shift
    assert carrier._leg_shift("ТК1", plan, booked=True) == 0
    detail = carrier._min_rate_detail("ТК1", cargo)
    assert detail is not None and not detail["via_round"]
    assert detail["position_rub"] == shift
    named = detail["rate_rub"]
    assert carrier._decide("ТК1", cargo, named)[0] is None
    assert carrier._decide("ТК1", cargo, named - 1)[0] == "low_rate"
    _scheme(engine, day_cost=0, share=share)
    assert carrier._min_rate("ТК1", cargo) == named + shift


def test_trip_into_a_city_where_own_trucks_wait_costs_more(engine: WorldEngine) -> None:
    """Затор не переезжает: чем больше своих машин ждёт груз в городе выгрузки, тем дороже рейс туда."""
    sim = _world(engine)
    now = engine.clock.now
    trucks = sim._company_trucks("ТК1")
    cargo = _flat(now, cargo_id="C-NN", dest="nnov", dest_city_id=135, price_rub=40_000)
    sim.add_cargo(cargo)
    plan = plan_trip(engine, trucks[0], cargo)
    assert plan is not None
    free = sim.carrier._min_rate("ТК1", cargo)
    assert free is not None
    # Три машины ТК уже едут в Нижний без следующего рейса и будут там раньше этой.
    for truck in trucks[1:4]:
        truck.bindings.append(Binding(f"C-{truck.truck_id}", "msk", "nnov", now, plan.unload_end - timedelta(hours=1)))
    crowded = sim.carrier._min_rate("ТК1", cargo)
    assert crowded is not None and crowded > free
    # Разница — стоимость ожидания в очереди из трёх машин за вычетом того, что московская очередь
    # для этой машины стала короче.
    arrive = sim.carrier._wait_cost("ТК1", "nnov", plan.unload_end, trucks[0].truck_id)
    assert arrive > 0


def test_booked_trip_keeps_only_the_value_gap(engine: WorldEngine) -> None:
    """Решение по взятому рейсу принято: очередь в городе выезда на него больше не влияет."""
    sim = _world(engine)
    now = engine.clock.now
    truck = sim._company_trucks("ТК1")[0]
    cargo = _own_cargo(sim)
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    static = sim.carrier._shift("ТК1", "msk", "kzn")
    assert sim.carrier._leg_shift("ТК1", plan) != static
    assert sim.carrier._leg_shift("ТК1", plan, booked=True) == static
    cargo.price_rub = 20_000.0
    sim._settle()
    assert "C-OWN" in sim.deals and now == engine.clock.now
    stored = sim.plans["C-OWN"]
    assert sim.carrier._leg_shift("ТК1", stored) == static


@pytest.mark.parametrize("batch_size", [1, 2])
def test_booking_keeps_wait_shifts_from_before_any_assignment(engine: WorldEngine, batch_size: int) -> None:
    """Бронь меняет очередь, запас своих грузов и темп сделок, но не записанную оценку рейса."""
    sim = _world(engine)
    bookings = []
    for index, truck in enumerate(sim._company_trucks("ТК1")[:batch_size]):
        cargo = _flat(
            engine.clock.now, cargo_id=f"C-OWN-{index}", owner_company_id="ТК1", visibility=("ТК1",), price_rub=20_000
        )
        sim.add_cargo(cargo)
        plan = plan_trip(engine, truck, cargo)
        assert plan is not None
        bookings.append(Booking(plan, "own_fleet", "ТК1", None, None))
    before = {item.plan.cargo_id: sim.carrier._leg_shift("ТК1", item.plan) for item in bookings}
    assert sim._try_commit_many(bookings) is None
    assert sim._carrier_deals["ТК1"] == DEALS + batch_size
    # Повторный расчёт уже видит назначенные машины и грузы: сохранять его в сделку нельзя.
    after = {item.plan.cargo_id: sim.carrier._leg_shift("ТК1", item.plan, booked=False) for item in bookings}
    assert after != before
    assert {cargo_id: deal.position_rub for cargo_id, deal in sim.deals.items()} == before


def test_wait_in_the_middle_of_a_round_cancels(engine: WorldEngine) -> None:
    """У круга очередь в промежуточном городе входит в оба плеча с разным знаком."""
    sim = _world(engine)
    now = engine.clock.now
    truck, other, *_rest = sim._company_trucks("ТК1")
    # В Казани к приезду машины уже стоит своя машина без рейса: ждать там пришлось бы.
    other.bindings.append(Binding("C-AHEAD", "msk", "kzn", now, now + timedelta(hours=12)))
    out = _flat(now, cargo_id="C-KZN", price_rub=40_000)
    home = _back(now, cargo_id="C-BACK")
    sim.add_cargo(out)
    sim.add_cargo(home)
    first = plan_trip(engine, truck, out)
    assert first is not None
    second = sim.carrier._second_plan(truck, first, home)
    assert second is not None and second.depart_at == first.unload_end
    carrier = sim.carrier
    middle = carrier._wait_cost("ТК1", "kzn", first.unload_end, truck.truck_id)
    assert middle > 0
    leave = carrier._wait_cost("ТК1", "msk", first.depart_at, truck.truck_id)
    back = carrier._wait_cost("ТК1", "msk", second.unload_end, truck.truck_id)
    assert carrier._wait_shift("ТК1", first) == leave - middle
    assert carrier._wait_shift("ТК1", second) == middle - back
    # Сумма поправок круга: ценность города сокращается целиком, от ожидания остаются концы маршрута.
    shifts = [carrier._leg_shift("ТК1", plan) for plan in (first, second)]
    assert sum(shifts) == leave - back
    assert sim._try_commit_many([
        Booking(first, "carriage", "Эксп1", out.price_rub, None, home.cargo_id),
        Booking(second, "carriage", "Эксп1", home.price_rub, None, out.cargo_id),
    ]) is None
    assert [sim.deals[plan.cargo_id].position_rub for plan in (first, second)] == shifts


def test_named_rate_with_the_wait_is_the_lowest_rate_the_carrier_accepts(engine: WorldEngine) -> None:
    """«Готов от X» и проверка принятия считают одно и то же и с поправкой на ожидание."""
    sim = _world(engine)
    now = engine.clock.now
    worse = _flat(now, cargo_id="C-KZN", price_rub=40_000)
    better = _flat(now, cargo_id="C-NN", dest="nnov", dest_city_id=135, price_rub=40_000)
    for cargo in (worse, better):
        sim.add_cargo(cargo)
        detail = sim.carrier._min_rate_detail("ТК1", cargo)
        assert detail is not None and not detail["via_round"]
        truck = engine.trucks[detail["truck_id"]]
        plan = plan_trip(engine, truck, cargo)
        assert plan is not None
        assert sim.carrier._wait_shift("ТК1", plan) > 0
        assert detail["position_rub"] == sim.carrier._leg_shift("ТК1", plan)
        named = detail["rate_rub"]
        assert named + detail["position_rub"] == detail["decision_rub"]
        assert sim.carrier._decide("ТК1", cargo, named)[0] is None
        assert sim.carrier._decide("ТК1", cargo, named - 1)[0] == "low_rate"


def test_bound_before_the_plan_is_never_below_the_exact_shift(engine: WorldEngine) -> None:
    """Отсев до плана берёт наибольшую возможную поправку: пару, которая проходит, он не теряет."""
    sim = _world(engine)
    now = engine.clock.now
    trucks = sim._company_trucks("ТК1")
    trucks[1].bindings.append(Binding("C-AHEAD", "msk", "sam", now, now + timedelta(hours=14)))
    for dest, city_id in (("kzn", 80), ("nnov", 135)):
        cargo = _flat(now, cargo_id=f"C-{dest}", dest=dest, dest_city_id=city_id, price_rub=40_000)
        sim.add_cargo(cargo)
        bound = sim.carrier._best_start_shift("ТК1", dest)
        for truck in trucks:
            plan = plan_trip(engine, truck, cargo)
            if plan is not None:
                assert sim.carrier._leg_shift("ТК1", plan) <= bound
    assert sim.carrier._wait_gain_limit("ТК1", "msk") == WAIT_PATIENCE_DAYS * DAY_COST + sim._wait_limit("ТК1", "msk")


def test_wait_never_touches_the_money_of_a_deal(engine: WorldEngine, tmp_path: Path) -> None:
    """Ожидание — оценка: ставка, себестоимость и прибыль сделки с поправкой и без неё одни и те же."""
    rows: dict[float, list[tuple[object, ...]]] = {}
    positions: dict[float, int] = {}
    for day_cost in (0.0, DAY_COST):
        world = WorldEngine(engine.scenario, seed=7, db_path=tmp_path / f"money{int(day_cost)}.sqlite")
        try:
            sim = _world(world, day_cost=day_cost)
            cargo = _own_cargo(sim)
            cargo.price_rub = 20_000.0
            sim._settle()
            deal = sim.deals["C-OWN"]
            positions[day_cost] = deal.position_rub
            assert (deal.customer_price_rub, deal.carrier_rate_rub) == (20_000.0, 20_000.0)
            sim.run_until(world.clock.now + timedelta(days=4))
            assert sim.cargos["C-OWN"].state == "delivered"
            rows[day_cost] = [
                (entry.company_id, entry.role, entry.revenue_rub, entry.cost_rub, entry.profit_rub, entry.cost_kind)
                for entry in sim.ledger
                if entry.cargo_id == "C-OWN"
            ]
        finally:
            world.close()
    assert rows[0.0] == rows[DAY_COST] == [("ТК1", "carrier", 20_000, 10_000, 10_000, "run_cost")]
    # Запись сделки помнит поправку вместе с ожиданием: машина уехала из московской очереди.
    assert positions[DAY_COST] > positions[0.0]


# --- Число схемы и сохранённые файлы ---


def test_day_cost_is_a_scheme_number_and_starts_on() -> None:
    assert DEFAULT_ALGORITHM.params.wait_day_cost == WAIT_DAY_COST_DEFAULT > 0
    document = default_document()
    document["params"]["wait_day_cost"] = 3_000
    assert parse_algorithm(document).params.wait_day_cost == 3_000
    document["params"]["wait_day_cost"] = -1
    with pytest.raises(AlgorithmError, match="Стоимость суток ожидания"):
        parse_algorithm(document)


def test_file_saved_before_the_wait_cost_gets_it_and_says_so() -> None:
    """Файл версии 12 поправки не знал: при чтении число записывается явно, и журнал об этом говорит."""
    old = default_document()
    old["version"] = 12
    del old["params"]["wait_day_cost"]
    upgraded = upgrade_document(old)
    assert upgraded["version"] == VERSION
    assert upgraded["params"]["wait_day_cost"] == WAIT_DAY_COST_DEFAULT
    assert upgraded["nodes"] == old["nodes"] and upgraded["edges"] == old["edges"]
    assert parse_algorithm(upgraded) == DEFAULT_ALGORITHM
    notes = upgrade_notes(old)
    assert len(notes) == 1
    assert f"Добавлена «Стоимость суток ожидания» {WAIT_DAY_COST_DEFAULT:g} ₽" in notes[0]
    assert "новое правило" in notes[0] and "поставить 0" in notes[0]
    # Исходный документ не тронут.
    assert "wait_day_cost" not in old["params"] and old["version"] == 12
    # Число, уже записанное в старый файл, остаётся как есть, и говорить не о чем.
    own = dict(old, params=dict(old["params"], wait_day_cost=0))
    assert upgrade_document(own)["params"]["wait_day_cost"] == 0
    assert upgrade_notes(own) == []
    # Файл нынешней версии молчит.
    assert upgrade_notes(default_document()) == [] and upgrade_notes(upgraded) == []
