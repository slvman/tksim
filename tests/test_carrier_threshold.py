"""ТК не везёт ниже порога ставки: «круг» только по живому рейсу той же машины, свой груз — по цене лестницы."""

from __future__ import annotations

from datetime import timedelta

from test_phase1_sim import _cargo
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


def test_finished_reverse_trip_does_not_lower_the_minimum_rate(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    _truck, plan = _book_back(sim, engine, rate=14_000)
    engine.advance_to(plan.unload_end + timedelta(hours=1))
    now = engine.clock.now
    cargo = _cargo(now, load_from=now, load_to=now + timedelta(days=6), created_at=now)
    sim.add_cargo(cargo)

    assert sim._min_rate("ТК2", cargo) == 11_000
    assert sim._decide("ТК2", cargo, 10_999) == ("low_rate", None)


def test_round_leg_counts_the_carrier_rate_not_the_customer_price(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now, load_to=now + timedelta(days=6))
    sim.add_cargo(cargo)
    _book_back(sim, engine, rate=10_500, price=14_000)

    # Круг: 10 500 + X >= (10 000 + 10 000) × 1,10 → X >= 11 500, это выше порога в один конец.
    assert sim._min_rate("ТК2", cargo) == 11_000
    assert sim._round_legs("ТК2", cargo) == [(next(iter(sim.plans.values())).truck_id, 10_500, 10_000)]


def test_round_rate_is_good_only_for_the_truck_with_the_reverse_trip(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now, load_to=now + timedelta(days=6))
    sim.add_cargo(cargo)
    truck, _plan = _book_back(sim, engine, rate=14_000)

    rounded = sim._min_rate("ТК2", cargo)
    assert rounded == 8_000
    plans = sim._ranked_plans("ТК2", cargo)
    assert len(plans) > 1
    assert [plan.truck_id for plan in sim._rate_plans("ТК2", cargo, rounded, 10_000, plans)] == [truck.truck_id]
    reason, plan = sim._decide("ТК2", cargo, rounded)
    assert reason is None and plan.truck_id == truck.truck_id


def test_booking_declines_a_round_rate_once_the_reverse_trip_is_over(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now, load_to=now + timedelta(days=10))
    sim.add_cargo(cargo)
    truck, plan = _book_back(sim, engine, rate=14_000)
    rounded = sim._min_rate("ТК2", cargo)
    offer = Offer(
        offer_id="O-ROUND",
        cargo_id=cargo.cargo_id,
        forwarder_id="Эксп1",
        carrier_id="ТК2",
        round=1,
        rate_rub=rounded,
        state="agreed",
        truck_id=truck.truck_id,
    )
    sim.offers[offer.offer_id] = offer
    engine.advance_to(plan.unload_end + timedelta(minutes=1))

    assert sim._on_deal_confirm("Эксп1", {"offer_id": offer.offer_id, "truck_id": truck.truck_id})
    assert offer.state == "declined" and offer.reason == "low_rate"
    assert offer.counter_rate_rub == 11_000
    assert cargo.cargo_id not in sim.deals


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

    cargo.price_rub = 10_999.0
    assert not sim._own_and_shared()

    cargo.price_rub = 11_000.0
    assert sim._own_and_shared()
    deal = sim.deals[cargo.cargo_id]
    assert (deal.kind, deal.carrier_id, deal.customer_price_rub) == ("own_fleet", "ТК1", 11_000.0)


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
    assert deal.created_at == now + timedelta(hours=3)
    assert deal.customer_price_rub == 11_000


def test_shared_lot_below_the_threshold_is_not_claimed(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now, cargo_id="C-LOT", owner_company_id=None, visibility=("ТК1", "ТК3"), shared=True)
    sim.add_cargo(cargo)

    assert not sim._own_and_shared()
    assert cargo.claims == [] and cargo.cargo_id not in sim.deals
