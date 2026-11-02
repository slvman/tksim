"""Порог ставки — маржа машины. Круг поверх неё: пара одной машины с общей маржой строго больше 5 %."""

from __future__ import annotations

from datetime import timedelta

from test_phase1_sim import _cargo
from tksim.agents.rules import combined_margin_clears, idle_relief, minimum_combined_rate, minimum_rate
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
    """Завершённый рейс не домой не даёт скидку парой. Встречная — у простаивающих машин."""
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    _truck, plan = _book_back(sim, engine, rate=14_000)
    engine.advance_to(plan.unload_end + timedelta(hours=1))
    now = engine.clock.now
    cargo = _cargo(now, load_from=now, load_to=now + timedelta(days=6), created_at=now)
    sim.add_cargo(cargo)

    hours = (now - engine.clock.start).total_seconds() / 3600
    idle_margin = max(0.0, 10 - idle_relief(hours))
    counter = sim._min_rate("ТК2", cargo)
    assert counter == minimum_rate(10_000, idle_margin)
    assert counter > 8_000
    assert sim._decide("ТК2", cargo, 8_000) == ("low_rate", None)
    assert sim._decide("ТК2", cargo, counter)[0] is None
    assert sim._decide("ТК2", cargo, counter - 1) == ("low_rate", None)


def test_live_pair_takes_the_second_leg_under_its_own_threshold(engine: WorldEngine) -> None:
    """Незавершённый рейс и новый груз на той же машине берутся оба, если общая маржа строго больше 5 %.

    Себестоимость каждого плеча 10 000. Ставка первого 14 000. Ровно 7 000 на втором — это 5 % на пару
    и отказ. 7 001 уже больше 5 %: плечо ниже себестоимости, обычный порог машины при этом не отменяется.
    """
    assert not combined_margin_clears(7_000, 14_000, 10_000, 10_000)
    assert combined_margin_clears(7_001, 14_000, 10_000, 10_000)
    assert minimum_combined_rate(14_000, 10_000, 10_000) == 7_001

    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now, load_to=now + timedelta(days=10))
    sim.add_cargo(cargo)
    truck, _plan = _book_back(sim, engine, rate=14_000)

    assert sim._decide("ТК2", cargo, 7_000) == ("low_rate", None)
    reason, plan = sim._decide("ТК2", cargo, 7_001)
    assert reason is None and plan is not None and plan.truck_id == truck.truck_id

    offer = Offer(
        offer_id="O-ROUND",
        cargo_id=cargo.cargo_id,
        forwarder_id="Эксп1",
        carrier_id="ТК2",
        round=1,
        rate_rub=7_001,
        state="agreed",
        truck_id=truck.truck_id,
    )
    sim.offers[offer.offer_id] = offer
    assert sim._on_deal_confirm("Эксп1", {"offer_id": offer.offer_id, "truck_id": truck.truck_id})
    assert cargo.cargo_id in sim.deals
    assert sim.deals[cargo.cargo_id].truck_id == truck.truck_id
    assert sim.deals[cargo.cargo_id].carrier_rate_rub == 7_001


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
        load_to=now + timedelta(days=10),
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
        load_to=now + timedelta(days=10),
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_300, ceiling_rub=10_300),
    )
    sim.add_cargo(outbound)
    sim.add_cargo(inbound)

    assert sim._own_and_shared()
    assert set(sim.deals) == {"C-OUT", "C-BACK"}
    assert sim.deals["C-OUT"].truck_id == sim.deals["C-BACK"].truck_id


def test_pair_is_not_taken_when_the_second_window_has_closed(engine: WorldEngine) -> None:
    """Обратный груз не успевает на погрузку после первого — круг не открывается, оба ждут порог."""
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    outbound = _cargo(
        now,
        cargo_id="C-OUT",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=10_800.0,
        load_to=now + timedelta(days=10),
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
        load_to=now + timedelta(hours=6),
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
