"""Порог ставки — маржа машины. Круг поверх неё: пара одной машины с общей маржой строго больше 5 %."""

from __future__ import annotations

from datetime import timedelta

from test_phase1_sim import _cargo
from tksim.agents.rules import (
    combined_margin_clears,
    minimum_combined_rate,
    minimum_rate,
    minimum_second_leg_rate,
    round_pair_allowed,
)
from tksim.cargo.ladder import Ladder
from tksim.rates.provider import GapRateProvider
from tksim.sim.planner import plan_trip
from tksim.sim.runner import Offer, WorldSim
from tksim.world.engine import WorldEngine


def _back(now, *, price: float = 14_000.0):
    return _cargo(
        now,
        cargo_id="C-BACK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=price,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price),
    )


def _book_back(sim: WorldSim, engine: WorldEngine, *, rate: float, price: float = 14_000.0):
    back = _back(engine.clock.now, price=price)
    sim.add_cargo(back)
    truck = next(truck for truck in engine.trucks.values() if truck.company_id == "ТК2")
    plan = plan_trip(engine, truck, back)
    assert plan is not None
    assert sim._commit(plan, kind="carriage", customer="Эксп1", rate=rate, offer_id=None)
    return truck, plan


def test_finished_non_home_trip_does_not_open_a_cheap_leg(engine: WorldEngine) -> None:
    """Завершённый рейс не домой не даёт скидку парой.

    Машина закончила в Москве и берёт груз оттуда без порожнего. Свободные в Волгограде
    дороже на порожний подгон и встречную не перебивают.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    _truck, plan = _book_back(sim, engine, rate=14_000)
    engine.advance_to(plan.unload_end + timedelta(hours=1))
    now = engine.clock.now
    cargo = _cargo(now, created_at=now)
    sim.add_cargo(cargo)

    counter = sim._min_rate("ТК2", cargo)
    reason, chosen = sim._decide("ТК2", cargo, counter)
    assert reason is None and chosen is not None and chosen.deadhead_km == 0
    trip = sim._trip_cost(cargo, "ТК2", 0)
    assert trip == 10_000
    margin = sim.carrier._truck_margin("ТК2", cargo, engine.trucks[chosen.truck_id])
    assert counter == minimum_rate(trip, margin)
    assert counter > 8_000
    assert sim._decide("ТК2", cargo, 8_000) == ("low_rate", None)
    assert sim._decide("ТК2", cargo, counter - 1) == ("low_rate", None)
    away = sim._trip_cost(cargo, "ТК2", sim._empty_km("vlg", cargo.origin))
    assert away is not None and away > trip


def test_live_plus_trip_is_not_extended_by_a_loss(engine: WorldEngine) -> None:
    """Уже прибыльный рейс не дополняется ставкой в себестоимость второго плеча.

    Исходящее плечо круга может быть ниже себестоимости. Обратное — нет.
    Ставка в себестоимость прибыль круга не растит: нужно ещё 20 % прибыли первого плеча.
    Плечо с этой прибавкой, даже ниже порога одной машины, круг берёт.
    """
    assert combined_margin_clears(7_001, 14_000, 10_000, 10_000)
    assert round_pair_allowed(7_001, 14_000, 10_000, 10_000)
    assert not round_pair_allowed(14_000, 7_001, 10_000, 10_000)
    assert round_pair_allowed(10_000, 14_000, 10_000, 10_000)
    assert not round_pair_allowed(10_500, 10_500, 10_000, 10_000)
    assert minimum_combined_rate(14_000, 10_000, 10_000) == 7_001

    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now)
    sim.add_cargo(cargo)
    back_rate = 30_000.0
    truck, back_plan = _book_back(sim, engine, rate=back_rate, price=back_rate)
    back = sim.cargos["C-BACK"]
    second = sim._trip_cost(cargo, "ТК2", 0)
    partner = sim._trip_cost(back, "ТК2", back_plan.deadhead_km)
    assert second == 10_000 and partner is not None and partner > second
    floor = minimum_combined_rate(back_rate, second, partner)
    assert floor < second
    assert not round_pair_allowed(back_rate, floor, partner, second)
    assert partner < back_rate
    lifted = minimum_second_leg_rate(back_rate, second, partner)
    assert lifted > second
    assert not round_pair_allowed(back_rate, second, partner, second)
    assert round_pair_allowed(back_rate, lifted, partner, second)
    assert not round_pair_allowed(back_rate, lifted - 1, partner, second)

    assert sim._decide("ТК2", cargo, floor) == ("low_rate", None)
    assert sim._decide("ТК2", cargo, second) == ("low_rate", None)
    margin = sim.carrier._negotiated_margin("ТК2", cargo, engine.trucks[truck.truck_id])
    direct = minimum_rate(second, margin)
    assert second < direct < lifted
    detail = sim.carrier._min_rate_detail("ТК2", cargo)
    assert detail is not None and detail["rate_rub"] == direct and detail["via_round"] is False
    assert detail["margin_rub"] > 0
    reason, plan = sim._decide("ТК2", cargo, lifted)
    assert reason is None and plan is not None and plan.truck_id == truck.truck_id and plan.deadhead_km == 0

    offer = Offer(
        offer_id="O-ROUND",
        cargo_id=cargo.cargo_id,
        forwarder_id="Эксп1",
        carrier_id="ТК2",
        round=1,
        rate_rub=lifted,
        state="agreed",
        truck_id=truck.truck_id,
    )
    sim.offers[offer.offer_id] = offer
    assert sim._on_deal_confirm("Эксп1", {"offer_id": offer.offer_id, "truck_id": truck.truck_id})
    assert cargo.cargo_id in sim.deals
    assert sim.deals[cargo.cargo_id].truck_id == truck.truck_id
    assert sim.deals[cargo.cargo_id].carrier_rate_rub == lifted


def test_second_leg_quote_names_the_lift_when_it_beats_the_direct_rate(engine: WorldEngine) -> None:
    """Прибыль первого плеча скромная: круг дешевле прямой ставки, но уже не в ноль.

    Прибавка 20 % от 4 000 ₽ — 800 ₽. Ставка второго плеча на 800 ₽ выше себестоимости.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now)
    sim.add_cargo(cargo)
    back = _back(now, price=1)
    sim.add_cargo(back)
    truck = next(item for item in engine.trucks.values() if item.company_id == "ТК2")
    plan = plan_trip(engine, truck, back)
    assert plan is not None
    partner = sim._trip_cost(back, "ТК2", plan.deadhead_km)
    assert partner is not None
    back_rate = float(partner + 4_000)
    assert sim._commit(plan, kind="carriage", customer="Эксп1", rate=back_rate, offer_id=None)
    second = sim._trip_cost(cargo, "ТК2", 0)
    assert second == 10_000
    lifted = minimum_second_leg_rate(back_rate, second, partner)
    direct = minimum_rate(second, sim.carrier._negotiated_margin("ТК2", cargo, engine.trucks[truck.truck_id]))
    assert second < lifted < direct
    assert lifted - second == 800
    detail = sim.carrier._min_rate_detail("ТК2", cargo)
    assert detail is not None
    assert detail["rate_rub"] == lifted and detail["via_round"] is True
    assert detail["margin_rub"] == 800
    assert sim._decide("ТК2", cargo, second) == ("low_rate", None)
    assert sim._decide("ТК2", cargo, lifted)[0] is None


def test_second_leg_at_cost_does_not_count_as_a_round_when_the_first_leg_is_in_profit() -> None:
    """Живой круг C-0003 + C-0010: ставка второго плеча в себестоимость прибыль круга не растит.

    Прибыль без плеча 27 073 ₽, себестоимость второго 119 590 ₽, прибавка 20 %.
    Ставка 125 005 ₽ даёт прибыль круга 32 488 ₽, на рубль ниже порога уже нет.
    """
    first_cost = 30_450
    first_rate = first_cost + 27_073
    second_cost = 119_590
    assert not round_pair_allowed(first_rate, second_cost, first_cost, second_cost, threshold_pct=6, lift_pct=20)
    rate = minimum_second_leg_rate(first_rate, second_cost, first_cost, threshold_pct=6, lift_pct=20)
    assert rate == 125_005
    without = first_rate - first_cost
    assert without + (rate - second_cost) >= without * 1.2
    assert without + (rate - 1 - second_cost) < without * 1.2
    assert minimum_second_leg_rate(first_rate, second_cost, first_cost, threshold_pct=6, lift_pct=0) == second_cost


def test_huge_lift_does_not_overflow_the_second_leg_rate() -> None:
    """Конечный, но огромный процент не роняет math.ceil. Конечной ставки прибавки нет."""
    rate = minimum_second_leg_rate(20_000, 10_000, 10_000, lift_pct=1e308)
    assert rate == 10_001
    assert not round_pair_allowed(20_000, rate, 10_000, 10_000, lift_pct=1e308)


def test_deadhead_on_the_first_leg_can_satisfy_the_lift(engine: WorldEngine) -> None:
    """Грубый отсев до плана не применяет прибавку: подгон первого плеча может её выполнить.

    Ставки по 12 000 ₽, гружёные себестоимости по 10 000 ₽, прибавка 200 %.
    Без подгона прибавка не сходится. Подгон первого на 1 000 ₽ опускает его прибыль
    до 1 000 ₽, прибыль второго 2 000 ₽ — прибавка есть, общая маржа выше 5 %.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    assert sim.carrier._either_order_allowed(12_000, 10_000, 12_000, 10_000, threshold=5)
    assert not round_pair_allowed(12_000, 12_000, 10_000, 10_000, threshold_pct=5, lift_pct=200)
    assert round_pair_allowed(12_000, 12_000, 11_000, 10_000, threshold_pct=5, lift_pct=200)
    assert not sim.carrier._either_order_allowed(1_000, 10_000, 1_000, 10_000, threshold=5)


def test_outbound_counter_can_sit_below_its_cost(engine: WorldEngine) -> None:
    """Встречная по исходящему плечу — минимум пары, даже ниже себестоимости этого плеча.

    Обратный свой груз свою себестоимость покрывает. Новой ₽/км нет.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now)
    back = _back(now, price=14_000)
    back.owner_company_id = "ТК1"
    back.visibility = ("ТК1",)
    sim.add_cargo(cargo)
    sim.add_cargo(back)
    loaded = sim._trip_cost(cargo, "ТК1", 0)
    assert loaded == 10_000
    circle = minimum_combined_rate(14_000, loaded, loaded)
    assert circle == 7_001 and circle < loaded
    assert sim._min_rate("ТК1", cargo) == circle
    assert sim._decide("ТК1", cargo, circle)[0] is None
    assert sim._decide("ТК1", cargo, circle - 1) == ("low_rate", None)


def test_own_cargo_waits_until_the_ladder_passes_the_carrier_threshold(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(
        now,
        cargo_id="C-OWN",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=9_500.0,
        ladder=Ladder(average_rub=10_000, step_pct=5, start_rub=9_500, ceiling_rub=14_000),
    )
    sim.add_cargo(cargo)

    assert not sim._own_and_shared()
    assert cargo.cargo_id not in sim.deals

    cargo.price_rub = 11_199.0
    assert not sim._own_and_shared()

    cargo.price_rub = 11_200.0
    assert sim._own_and_shared()
    deal = sim.deals[cargo.cargo_id]
    assert (deal.kind, deal.carrier_id, deal.customer_price_rub) == ("own_fleet", "ТК1", 11_200.0)


def test_own_cargo_is_taken_in_the_ladder_run_without_a_loss(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(
        now,
        cargo_id="C-OWN",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=9_500.0,
        ladder=Ladder(average_rub=10_000, step_pct=5, start_rub=9_500, ceiling_rub=14_000),
    )
    sim.add_cargo(cargo)
    sim.run_until(now + timedelta(hours=4))

    deal = sim.deals[cargo.cargo_id]
    assert deal.kind == "own_fleet"
    assert deal.created_at == now + timedelta(hours=4)
    assert deal.customer_price_rub == 11_500


def test_two_own_cargos_are_both_taken_when_the_pair_clears_five_percent(engine: WorldEngine) -> None:
    """Оба своих груза ниже обычного порога, но одна машина успевает их подряд и общая маржа больше 5 %."""
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    outbound = _cargo(
        now,
        cargo_id="C-OUT",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=10_800.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_800, ceiling_rub=10_800),
    )
    inbound = _cargo(
        now,
        cargo_id="C-BACK",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=10_300.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_300, ceiling_rub=10_300),
    )
    sim.add_cargo(outbound)
    sim.add_cargo(inbound)

    assert sim._own_and_shared()
    assert set(sim.deals) == {"C-OUT", "C-BACK"}
    assert sim.deals["C-OUT"].truck_id == sim.deals["C-BACK"].truck_id


def test_pair_is_not_taken_when_the_second_deadline_has_passed(engine: WorldEngine) -> None:
    """Обратный груз не успевает на погрузку после первого — круг не открывается, оба ждут порог."""
    from dataclasses import replace

    engine.scenario = replace(engine.scenario, cargo=replace(engine.scenario.cargo, expire_days=1))
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    outbound = _cargo(
        now,
        cargo_id="C-OUT",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=10_800.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_800, ceiling_rub=10_800),
    )
    inbound = _cargo(
        now,
        cargo_id="C-BACK",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=10_300.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_300, ceiling_rub=10_300),
    )
    sim.add_cargo(outbound)
    sim.add_cargo(inbound)

    assert not sim._own_and_shared()
    assert sim.deals == {}


def test_shared_lot_below_the_threshold_is_not_claimed(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now, cargo_id="C-LOT", owner_company_id=None, visibility=("ТК1", "ТК3"), shared=True)
    sim.add_cargo(cargo)

    assert not sim._own_and_shared()
    assert cargo.claims == [] and cargo.cargo_id not in sim.deals
