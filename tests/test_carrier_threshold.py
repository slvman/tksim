"""Порог ставки — маржа машины. Круг поверх неё: пара одной машины с общей маржой строго больше 5 %."""

from __future__ import annotations

from datetime import timedelta

from test_phase1_sim import _cargo
from tksim.agents.rules import combined_margin_clears, minimum_combined_rate, minimum_rate, round_pair_allowed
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
    """Уже прибыльный рейс не дополняется ставкой ниже себестоимости второго плеча.

    Исходящее плечо круга может быть ниже себестоимости. Обратное — нет.
    Плечо, которое покрывает свою себестоимость и не дотягивает до порога машины, круг берёт.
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
    assert round_pair_allowed(back_rate, second, partner, second)

    assert sim._decide("ТК2", cargo, floor) == ("low_rate", None)
    quote = sim._min_rate("ТК2", cargo)
    assert quote is not None and quote >= second
    margin = sim.carrier._negotiated_margin("ТК2", cargo, engine.trucks[truck.truck_id])
    assert second < minimum_rate(second, margin)
    reason, plan = sim._decide("ТК2", cargo, second)
    assert reason is None and plan is not None and plan.truck_id == truck.truck_id and plan.deadhead_km == 0

    offer = Offer(
        offer_id="O-ROUND",
        cargo_id=cargo.cargo_id,
        forwarder_id="Эксп1",
        carrier_id="ТК2",
        round=1,
        rate_rub=second,
        state="agreed",
        truck_id=truck.truck_id,
    )
    sim.offers[offer.offer_id] = offer
    assert sim._on_deal_confirm("Эксп1", {"offer_id": offer.offer_id, "truck_id": truck.truck_id})
    assert cargo.cargo_id in sim.deals
    assert sim.deals[cargo.cargo_id].truck_id == truck.truck_id
    assert sim.deals[cargo.cargo_id].carrier_rate_rub == second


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
