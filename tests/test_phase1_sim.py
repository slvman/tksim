from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path

from tksim.cargo.ladder import Ladder
from tksim.cargo.model import Cargo
from tksim.rates.provider import FixtureRateProvider, GapRateProvider
from tksim.scenario import Scenario
from tksim.sim.planner import plan_trip
from tksim.sim.runner import Negotiation, WorldSim
from tksim.world.engine import WorldEngine
from tksim.world.movement import add_movement, add_work, in_work, movement_seconds
from tksim.world.routing import arrive_at


def _cargo(now, **overrides) -> Cargo:
    fields = dict(
        cargo_id="C-EXT",
        owner_company_id="Эксп1",
        visibility=("Эксп1",),
        shared=False,
        channel="private",
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        weight_t=20.0,
        body_type="tent",
        created_at=now,
        price_rub=10_000.0,
        source="average_prices",
        vat_basis="without_vat",
        demo=True,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_000, ceiling_rub=14_000),
    )
    fields.update(overrides)
    return Cargo(**fields)


def _offer(cargo: Cargo, offer_id: str, carrier_id: str, rate: float) -> dict:
    return {
        "run": "ignored",
        "type": "offer",
        "offer_id": offer_id,
        "cargo_id": cargo.cargo_id,
        "forwarder_id": "Эксп1",
        "rate_rub": rate,
        "round": 1,
    }


def test_workday_jump_replaces_the_night_skip(scenario: Scenario) -> None:
    seconds = movement_seconds(700, scenario.speed_kmh)
    assert seconds == scenario.day_seconds == 10 * 3600
    arrival = add_movement(
        scenario.clock_start,
        seconds,
        day_start=scenario.day_start,
        day_end=scenario.day_end,
    )
    assert arrival == scenario.clock_start.replace(hour=18)
    evening = scenario.clock_start.replace(hour=17)
    later = arrive_at(scenario, evening, "msk", "kzn")
    jumped = add_work(evening, 2 * 3600, day_start=scenario.day_start, day_end=scenario.day_end)
    assert jumped == evening + timedelta(days=1, hours=-8)
    assert later > evening
    assert in_work(later, scenario.day_start, scenario.day_end) or later.hour == 18


def test_future_booking_while_the_truck_is_still_on_a_trip(engine: WorldEngine) -> None:
    now = engine.clock.now
    truck = "ТК1-1"
    assert engine.assign(
        truck,
        "C-NOW",
        origin="msk",
        dest="kzn",
        window_from=now,
        window_to=now + timedelta(hours=4),
    ).ok
    cargo = _cargo(
        now,
        cargo_id="C-LATER",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
    )
    plan = plan_trip(engine, engine.trucks[truck], cargo)
    assert plan is not None
    assert plan.depart_at >= now + timedelta(hours=4)
    assert engine.cargo_at(truck, now) == "C-NOW"
    booked = engine.assign(
        truck,
        cargo.cargo_id,
        origin=plan.origin_city,
        dest=plan.dest_city,
        window_from=plan.depart_at,
        window_to=plan.unload_end,
    )
    assert booked.ok
    assert engine.cargo_at(truck, now) == "C-NOW"
    assert engine.cargo_at(truck, plan.depart_at) == cargo.cargo_id
    engine.audit()


def test_carrier_keeps_the_most_expensive_offer_and_does_not_call_it_low_rate(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now)
    sim.add_cargo(cargo)
    sim._on_offer("ТК1", _offer(cargo, "cheap", "ТК1", 11_200), None)
    opened = sim.boards["ТК1"].until
    sim._on_offer("ТК1", _offer(cargo, "rich", "ТК1", 11_400), None)
    assert sim.boards["ТК1"].until == opened
    assert sim.offers["cheap"].state == "sent"
    assert sim.offers["rich"].state == "sent"
    sim._close_board("ТК1")
    assert sim.offers["rich"].state == "ready"
    assert sim.offers["cheap"].state == "declined"
    assert sim.offers["cheap"].reason == "no_truck"
    assert engine.cargo_at(sim.offers["rich"].truck_id, now) is None
    _propose_and_book(sim, "rich")
    assert sim.deals[cargo.cargo_id].kind == "carriage"
    assert engine.cargo_at(sim.offers["rich"].truck_id, now) == cargo.cargo_id
    engine.audit()


def _propose_and_book(sim: WorldSim, offer_id: str) -> None:
    """Экспедитор предлагает сделку, ТК подтверждает перевозку, экспедитор бронирует."""
    offer = sim.offers[offer_id]
    offer.state = "proposed"
    sim._on_propose(offer.carrier_id, {"offer_id": offer_id})
    if offer.state == "agreed":
        sim._on_deal_confirm(offer.forwarder_id, {"offer_id": offer_id, "truck_id": offer.truck_id})


def test_instant_take_skips_the_collection_window(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now)
    sim.add_cargo(cargo)
    sim._on_offer("ТК1", _offer(cargo, "hot", "ТК1", 11_700), None)
    assert "ТК1" not in sim.boards
    assert sim.offers["hot"].state == "ready"
    assert sim.offers["hot"].truck_id is not None
    assert engine.trucks[sim.offers["hot"].truck_id].cargo_id is None
    assert engine.trucks[sim.offers["hot"].truck_id].bindings == []


def test_proposal_later_than_ready_replans_the_trip(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now, cargo_id="C-LATE-CONFIRM")
    sim.add_cargo(cargo)
    sim._on_offer("ТК1", _offer(cargo, "hot", "ТК1", 11_700), None)
    offer = sim.offers["hot"]
    assert offer.state == "ready"
    truck_id = offer.truck_id
    first_eta = offer.eta
    later = engine.clock.now + timedelta(minutes=45)
    engine.advance_to(later)
    _propose_and_book(sim, "hot")
    assert offer.state == "confirmed"
    assert offer.reason is None
    assert offer.truck_id == truck_id
    assert sim.deals[cargo.cargo_id].kind == "carriage"
    assert sim.plans[cargo.cargo_id].depart_at >= later > first_eta
    assert engine.cargo_at(truck_id, sim.plans[cargo.cargo_id].depart_at) == cargo.cargo_id
    engine.audit()


def test_proposal_reports_late_when_the_loading_deadline_has_passed(engine: WorldEngine) -> None:
    from dataclasses import replace

    from tksim.sim.planner import load_deadline

    # Короткий срок снятия: после «Готов» часы уходят за deadline, подтверждение даёт late.
    engine.scenario = replace(engine.scenario, cargo=replace(engine.scenario.cargo, expire_days=1))
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(now, cargo_id="C-LATE-WINDOW")
    sim.add_cargo(cargo)
    # Не снимать груз по expire, пока проверяем отказ на предложении сделки.
    sim._expire_at[cargo.cargo_id] = now + timedelta(days=30)
    sim._on_offer("ТК1", _offer(cargo, "hot", "ТК1", 11_700), None)
    offer = sim.offers["hot"]
    assert offer.state == "ready"
    engine.advance_to(load_deadline(engine, cargo) + timedelta(minutes=1))
    _propose_and_book(sim, "hot")
    assert offer.state == "declined"
    assert offer.reason == "late"
    assert cargo.cargo_id not in sim.deals
    assert all(not truck.bindings for truck in engine.trucks.values())
    engine.audit()


def test_low_rate_cuts_margin_by_ten_points_after_thirty_minutes(engine: WorldEngine) -> None:
    from tksim.agents.rules import offer_rate

    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    # Цена 12 000: встречная 11 200 выше потолка 10 800, но в пределах 10 % — уходит максимум.
    cargo = _cargo(engine.clock.now, cargo_id="C-LOW", price_rub=12_000)
    sim.add_cargo(cargo)
    sim._settle()
    negotiation = sim.negotiations[cargo.cargo_id]
    assert negotiation.margin_pct == 15
    assert any(sim.offers[offer_id].reason == "low_rate" for offer_id in negotiation.offered.values())
    counters = [sim.offers[offer_id].counter_rate_rub for offer_id in negotiation.offered.values()]
    start = engine.clock.now
    ceiling = offer_rate(12_000, 10)
    # После запроса цены ушёл максимум экспедитора (раунд 2); ставка ТК всё ещё выше потолка.
    maximum = [
        offer
        for offer in sim.offers.values()
        if offer.cargo_id == cargo.cargo_id and offer.round == 2
    ]
    assert maximum and all(offer.rate_rub == ceiling and offer.reason == "low_rate" for offer in maximum)
    sim.run_until(start + timedelta(minutes=31))
    assert sim.negotiations[cargo.cargo_id].margin_pct == 10
    assert all(rate is not None and rate > ceiling for rate in counters)
    # После снижения маржи новый раунд со ставкой не уходит: встречная всё ещё выше потолка.
    rounds = sorted(offer.round for offer in sim.offers.values() if offer.cargo_id == cargo.cargo_id)
    assert rounds == [1] * len(maximum) + [2] * len(maximum)
    assert negotiation.next_round_at == start + timedelta(minutes=30, hours=2)


def test_own_cargo_keeps_the_last_truck_and_forwarder_hears_no_truck(engine: WorldEngine) -> None:
    now = engine.clock.now
    # Занятость дольше срока снятия груза: иначе после рейса машина ещё успевает к внешнему.
    busy_until = now + timedelta(days=engine.scenario.cargo.expire_days + 2)
    for index, truck_id in enumerate(("ТК1-2", "ТК1-3", "ТК1-4", "ТК1-5"), start=1):
        assert engine.assign(
            truck_id,
            f"busy-{index}",
            origin="msk",
            dest="kzn",
            window_from=now,
            window_to=busy_until,
        ).ok
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    own = _cargo(now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",))
    external = _cargo(now, cargo_id="C-EXT")
    sim.add_cargo(own)
    sim.add_cargo(external)
    plans = sim._ranked_plans("ТК1", external)
    assert plans and all(sim._blocks_own("ТК1", candidate) for candidate in plans)
    reason, plan = sim._decide("ТК1", external, 11_200)
    assert reason == "no_truck"
    assert plan is None


def test_held_truck_gives_no_counter_rate(engine: WorldEngine) -> None:
    now = engine.clock.now
    busy_until = now + timedelta(days=engine.scenario.cargo.expire_days + 2)
    for index, truck_id in enumerate(("ТК1-2", "ТК1-3", "ТК1-4", "ТК1-5"), start=1):
        assert engine.assign(
            truck_id,
            f"busy-{index}",
            origin="msk",
            dest="kzn",
            window_from=now,
            window_to=busy_until,
        ).ok
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim.add_cargo(_cargo(now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",)))
    external = _cargo(now, cargo_id="C-EXT")
    sim.add_cargo(external)
    assert sim._decide("ТК1", external, 5_000) == ("no_truck", None)


def test_truck_on_a_trip_is_held_for_own_cargo_by_the_city_it_will_be_free_in(engine: WorldEngine) -> None:
    now = engine.clock.now
    busy_until = now + timedelta(days=engine.scenario.cargo.expire_days + 2)
    for index, truck_id in enumerate(("ТК1-2", "ТК1-3", "ТК1-4", "ТК1-5"), start=1):
        assert engine.assign(
            truck_id,
            f"busy-{index}",
            origin="msk",
            dest="kzn",
            window_from=now,
            window_to=busy_until,
        ).ok
    assert engine.assign(
        "ТК1-1", "trip", origin="msk", dest="kzn", window_from=now, window_to=now + timedelta(hours=15)
    ).ok
    assert engine.trucks["ТК1-1"].city == "msk"
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim.add_cargo(_cargo(now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",)))
    back = _cargo(
        now,
        cargo_id="C-BACK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
    )
    sim.add_cargo(back)
    reason, plan = sim._decide("ТК1", back, 14_000)
    assert reason is None
    assert plan is not None and plan.truck_id == "ТК1-1" and plan.origin_city == "kzn"


def test_earliest_eta_gets_the_deal_and_the_other_ready_carrier_is_released(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(
        now,
        cargo_id="C-ETA",
        origin="vlg",
        dest="msk",
        origin_city_id=36,
        dest_city_id=3611,
    )
    sim.add_cargo(cargo)
    sim._on_offer("ТК2", _offer(cargo, "near", "ТК2", 16_000), None)
    # ТК1 едет в Волгоград порожняком: ставка должна покрыть и этот подгон.
    sim._on_offer("ТК1", _offer(cargo, "far", "ТК1", 28_000), None)
    sim._close_board("ТК2")
    sim._close_board("ТК1")
    near = sim.offers["near"]
    far = sim.offers["far"]
    assert near.state == "ready"
    assert far.state == "ready"
    assert near.eta < far.eta
    conversation_near = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК2", cargo_id=cargo.cargo_id, title="ETK")
    conversation_far = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo.cargo_id, title="ETK")
    near.conversation_id = conversation_near.conversation_id
    far.conversation_id = conversation_far.conversation_id
    negotiation = Negotiation(
        forwarder_id="Эксп1",
        margin_pct=15,
        collect_until=now - timedelta(minutes=1),
        offered={"ТК2": "near", "ТК1": "far"},
    )
    sim.negotiations[cargo.cargo_id] = negotiation
    assert sim._advance_negotiation("Эксп1", cargo, negotiation)
    assert near.state == "proposed" and far.state == "ready"
    assert negotiation.proposed == ["near"]
    assert all(not truck.bindings for truck in engine.trucks.values())
    sim._read_inbox("ТК2")
    sim._read_inbox("ТК1")
    assert near.state == "agreed"
    assert all(not truck.bindings for truck in engine.trucks.values())
    assert sim._forwarder_inbox("Эксп1")
    assert negotiation.chosen == "near"
    assert near.state == "confirmed"
    assert far.state == "released"
    assert sim.deals[cargo.cargo_id].truck_id == near.truck_id
    assert engine.cargo_at(far.truck_id, now) is None
    assert engine.cargo_at(near.truck_id, now) == cargo.cargo_id
    engine.audit()


def test_duplicate_offer_and_bad_envelope_do_not_move_the_world(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now, cargo_id="C-DUP")
    sim.add_cargo(cargo)
    conversation = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo.cargo_id, title="ETK")
    envelope = _offer(cargo, "once", "ТК1", 11_200)
    envelope["run"] = engine.run_id
    sim.bus.send(
        conversation_id=conversation.conversation_id,
        sender="Эксп1",
        recipient="ТК1",
        text="без конверта",
        envelope=None,
        message_id="bad",
    )
    sim.bus.send(
        conversation_id=conversation.conversation_id,
        sender="Эксп1",
        recipient="ТК1",
        text="ставка",
        envelope=envelope,
        message_id="m-1",
    )
    assert sim._read_inbox("ТК1")
    assert sim._rating("Эксп1", "ТК1").requests == 1
    sim.bus.redeliver("m-1")
    sim._read_inbox("ТК1")
    assert sim._rating("Эксп1", "ТК1").requests == 1
    sim.bus.send(
        conversation_id=conversation.conversation_id,
        sender="Эксп1",
        recipient="ТК1",
        text="ставка ещё раз",
        envelope=envelope,
        message_id="m-2",
    )
    sim._read_inbox("ТК1")
    assert sim._rating("Эксп1", "ТК1").requests == 1
    assert "bad" not in sim.offers


def test_week_keeps_invariants(scenario: Scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "week.sqlite")
    try:
        provider = FixtureRateProvider.from_path(Path(__file__).parent / "fixtures" / "average_prices_demo.json")
        sim = WorldSim(engine, provider, seed=4)
        started = time.monotonic()
        summary = sim.run_until(scenario.clock_start + timedelta(days=7))
        elapsed = time.monotonic() - started
    finally:
        engine.close()
    assert elapsed < 60
    assert summary.created == summary.delivered + summary.expired + summary.open
    assert summary.created > 0
    limit = timedelta(days=scenario.cargo.expire_days)
    horizon = scenario.clock_start + timedelta(days=7)
    for cargo in sim.cargos.values():
        assert cargo.channel == "private"
        if cargo.shared:
            assert 2 <= len(cargo.visibility) <= 4
        if cargo.state in {"delivered", "expired"}:
            continue
        age = horizon - cargo.created_at
        assert age < limit or cargo.state in {"assigned", "loading", "in_transit"}
    assert all(cargo.weight_t == 20 and cargo.volume_m3 == 82 and cargo.body_type == "tent" for cargo in sim.cargos.values())
    assert all(cargo.price_rub is not None and cargo.ladder is not None for cargo in sim.cargos.values())
    assert all(deal.kind in {"own_fleet", "carriage"} for deal in sim.deals.values())
    assert any(deal.kind == "carriage" for deal in sim.deals.values())
    assert engine.scenario.flags.subcontract is False
    for company in scenario.companies:
        assert sim.bus.open_count(company.company_id) <= scenario.policy.open_dialogs_max
    engine.audit()


def test_forwarder_replies_are_acked_after_the_world_processed_them(scenario: Scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "acks.sqlite")
    try:
        provider = FixtureRateProvider.from_path(Path(__file__).parent / "fixtures" / "average_prices_demo.json")
        sim = WorldSim(engine, provider, seed=4)
        sim.run_until(scenario.clock_start + timedelta(days=3))
        sim._settle()
        forwarders = {company.company_id for company in scenario.companies if company.kind == "forwarder"}
        replies = [message for message in sim.bus.messages.values() if message.recipient in forwarders]
        assert replies
        assert all(message.acked for message in replies)
        assert not [message for message in sim.bus.messages.values() if not message.acked]
    finally:
        engine.close()


def test_shared_lot_goes_to_a_current_claimant_when_the_earlier_one_lost_its_truck(engine: WorldEngine) -> None:
    from tksim.cargo.model import Claim

    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    cargo = _cargo(
        now,
        cargo_id="C-LOT",
        owner_company_id=None,
        visibility=("ТК1", "ТК3"),
        shared=True,
        price_rub=18_720.0,
    )
    cargo.claims.append(Claim("ТК1", now - timedelta(days=1), now - timedelta(hours=1)))
    sim.add_cargo(cargo)
    best_plan = sim._best_plan
    sim._best_plan = lambda carrier_id, item, *, external: (
        None if carrier_id == "ТК1" else best_plan(carrier_id, item, external=external)
    )
    assert sim._own_and_shared()
    deal = sim.deals["C-LOT"]
    assert (deal.kind, deal.carrier_id, deal.customer_id) == ("own_fleet", "ТК3", "ТК3")


def test_rating_counts_cargos_not_round_messages(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now)
    sim.add_cargo(cargo)
    sim._on_offer("ТК1", _offer(cargo, "low-1", "ТК1", 8_000), None)
    sim._on_offer("ТК1", _offer(cargo, "low-2", "ТК1", 8_500), None)
    sim._on_offer("ТК1", _offer(cargo, "high", "ТК1", 12_000), None)
    sim._on_offer("ТК2", _offer(cargo, "other", "ТК2", 8_000), None)
    assert sim.offers["high"].state == "ready"
    assert (sim._rating("Эксп1", "ТК1").requests, sim._rating("Эксп1", "ТК1").accepted) == (1, 1)
    assert sim._score("Эксп1", "ТК1") == 1.0
    assert sim._score("Эксп1", "ТК2") == 0.0
    assert sim._score("Эксп2", "ТК1") == 0.0
