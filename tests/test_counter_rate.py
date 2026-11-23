from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import with_second_leg_lift
from test_phase1_sim import _cargo, _offer
from test_unclaimed_raise import quoted_ceiling
from tksim.agents.rules import (
    carrier_ask_too_high,
    minimum_combined_rate,
    minimum_rate,
    minimum_second_leg_rate,
    offer_rate,
)
from tksim.bus.envelope import parse
from tksim.cargo.ladder import Ladder
from tksim.rates.provider import GapRateProvider
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.world.engine import WorldEngine
from tksim.world.movement import subtract_work


def _sim(engine: WorldEngine, *, price: float, carriers=("ТК1",)) -> tuple[WorldSim, object]:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim._targets = lambda forwarder_id, cargo: list(carriers)
    cargo = _cargo(
        engine.clock.now,
        cargo_id="C-CNT",
        price_rub=price,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price + 4_000),
    )
    sim.add_cargo(cargo)
    return sim, cargo


def _replies(sim: WorldSim, kind: str) -> list[dict]:
    return [
        message.envelope
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == kind
    ]


def test_low_rate_decline_carries_the_minimum_acceptable_rate(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now)
    sim.add_cargo(cargo)
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo.cargo_id, title="ETK")
    sim._on_offer("ТК1", _offer(cargo, "low", "ТК1", 8_500), dialog.conversation_id)
    offer = sim.offers["low"]
    assert offer.state == "declined" and offer.reason == "low_rate"
    assert offer.counter_rate_rub == 11_200

    assert sim._decide("ТК1", cargo, offer.counter_rate_rub)[0] is None
    assert sim._decide("ТК1", cargo, offer.counter_rate_rub - 1) == ("low_rate", None)

    decline = _replies(sim, "decline")[0]
    assert decline["reason"] == "low_rate" and decline["min_rate_rub"] == 11_200
    text = next(message.text for message in sim.bus.messages.values() if message.envelope == decline)
    assert text.splitlines()[0] == "Отказ: низкая ставка. Готов от 11\u00a0200 ₽."
    assert parse(text) == decline


def test_other_declines_have_no_counter_rate(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now)
    sim.add_cargo(cargo)
    sim._on_offer("ТК1", _offer(cargo, "a", "ТК1", 11_400), None)
    sim._on_offer("ТК1", _offer(cargo, "b", "ТК1", 11_200), None)
    sim._close_board("ТК1")
    assert sim.offers["b"].reason == "no_truck"
    assert sim.offers["b"].counter_rate_rub is None
    assert all("min_rate_rub" not in envelope for envelope in _replies(sim, "decline"))


@pytest.mark.parametrize("carrier_id", ["ТК1", "ТК3"])
def test_minimum_rate_is_exact_for_every_carrier(engine: WorldEngine, carrier_id: str) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now)
    sim.add_cargo(cargo)
    counter = sim._min_rate(carrier_id, cargo)
    assert counter is not None
    assert sim._decide(carrier_id, cargo, counter)[0] is None
    assert sim._decide(carrier_id, cargo, counter - 1) == ("low_rate", None)


def test_live_pair_lowers_the_counter_without_touching_other_trucks(engine: WorldEngine) -> None:
    """Незавершённый рейс поднимает обычную маржу этой машины и одновременно открывает круг.

    До сделки все машины ТК2 стоят в Волгограде: к грузу из Москвы входит порожний подгон.
    После рейса Казань → Москва эта машина забирает груз из Москвы без порожнего.
    Прибыль уже взятого плеча велика: дополнительная прибавка 20 % (у ТК2 она включена)
    поднимает круг выше прямой ставки, поэтому встречная — прямая маржа этой машины,
    не себестоимость. Остальные машины порожний по-прежнему платят.
    """
    with_second_leg_lift(engine, "ТК2", 20.0)
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    back_rate = 30_000.0
    back = _cargo(
        now,
        cargo_id="C-BACK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=back_rate,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=back_rate, ceiling_rub=back_rate),
    )
    cargo = _cargo(now)
    sim.add_cargo(back)
    sim.add_cargo(cargo)
    away = sim._empty_km("vlg", cargo.origin)
    before = minimum_rate(sim._trip_cost(cargo, "ТК2", away), 10)
    assert sim._min_rate("ТК2", cargo) == before
    truck = next(truck for truck in engine.trucks.values() if truck.company_id == "ТК2")
    plan = plan_trip(engine, truck, back)
    assert plan is not None and plan.deadhead_km > 0
    assert sim._commit(plan, kind="carriage", customer="Эксп1", rate=back_rate, offer_id=None)
    loaded = sim._trip_cost(cargo, "ТК2", 0)
    partner = sim._trip_cost(back, "ТК2", plan.deadhead_km)
    circle = minimum_combined_rate(back_rate, loaded, partner)
    lifted = minimum_second_leg_rate(back_rate, loaded, partner, lift_pct=20.0)
    solo = minimum_rate(loaded, 13)
    assert circle < loaded < solo < lifted < before
    detail = sim.carrier._min_rate_detail("ТК2", cargo)
    assert detail is not None and detail["rate_rub"] == solo and detail["via_round"] is False
    assert detail["margin_rub"] > 0
    plans = sim._ranked_plans("ТК2", cargo)
    assert sim._rate_plans("ТК2", cargo, circle, plans) == []
    assert sim._rate_plans("ТК2", cargo, loaded, plans) == []
    at_lift = sim._rate_plans("ТК2", cargo, lifted, plans)
    assert [item.truck_id for item in at_lift] == [truck.truck_id]
    assert truck.truck_id in [item.truck_id for item in sim._rate_plans("ТК2", cargo, solo, plans)]
    idle_plan = next(item for item in plans if item.truck_id != truck.truck_id)
    idle_rate = minimum_rate(sim._trip_cost(cargo, "ТК2", idle_plan.deadhead_km), 10)
    idle = [item.truck_id for item in sim._rate_plans("ТК2", cargo, idle_rate, plans)]
    assert truck.truck_id in idle and len(idle) == len(plans)


def test_forwarder_offers_the_counter_rate_at_once_and_the_deal_goes_through(engine: WorldEngine) -> None:
    sim, cargo = _sim(engine, price=12_500)
    start = engine.clock.now
    sim._settle()

    negotiation = sim.negotiations[cargo.cargo_id]
    first = sim.offers["O-C-CNT-1-1"]
    assert first.ask_price and first.state == "released" and first.counter_rate_rub == 11_200

    counter = next(offer for offer in sim.offers.values() if offer.round == 2)
    assert counter.rate_rub == 11_200
    assert counter.carrier_id == "ТК1"
    assert engine.clock.now == start
    assert negotiation.pending_cut is False and negotiation.next_round_at is None
    assert negotiation.margin_pct == 15

    offers_in_dialog = [
        message.envelope
        for message in sim.bus.messages.values()
        if message.conversation_id == first.conversation_id and message.envelope
    ]
    assert [item["type"] for item in offers_in_dialog][:3] == ["ask_price", "quote", "offer"]
    assert offers_in_dialog[2]["rate_rub"] == 11_200

    sim.run_until(start + timedelta(minutes=29))
    assert counter.state in {"accepted", "confirmed"}
    assert sim.negotiations[cargo.cargo_id].margin_pct == 15
    assert cargo.cargo_id in sim.deals
    deal = sim.deals[cargo.cargo_id]
    assert deal.kind == "carriage" and deal.carrier_rate_rub == 11_200
    assert counter.state == "confirmed"
    assert max(offer.round for offer in sim.offers.values()) == 2
    engine.audit()


def test_carrier_with_a_counter_above_the_margin_floor_is_not_asked_again(engine: WorldEngine) -> None:
    """Встречная выше потолка, но в пределах 10 % — максимум ушёл; дальше раунд со ставкой не повторяется."""
    sim, cargo = _sim(engine, price=12_000)
    start = engine.clock.now
    sim._settle()

    negotiation = sim.negotiations[cargo.cargo_id]
    first = sim.offers["O-C-CNT-1-1"]
    ceiling = offer_rate(12_000, 10)
    assert first.state == "released" and first.counter_rate_rub == 11_200
    assert ceiling < first.counter_rate_rub <= ceiling * 1.10
    maximum = next(offer for offer in sim.offers.values() if offer.round == 2)
    assert maximum.rate_rub == ceiling and maximum.reason == "low_rate"
    assert negotiation.pending_cut is True
    assert negotiation.next_round_at == start + timedelta(minutes=30)

    sim.run_until(start + timedelta(minutes=31))
    assert sim.negotiations[cargo.cargo_id].margin_pct == 10
    assert sorted(offer.round for offer in sim.offers.values()) == [1, 2]
    assert negotiation.next_round_at == start + timedelta(minutes=30, hours=2)
    assert cargo.cargo_id not in sim.deals


def test_each_declining_carrier_gets_only_its_own_acceptable_counter(engine: WorldEngine) -> None:
    """ТК1 уже в Москве. ТК3 едет из Казани порожняком: разрыв > 10 % — без максимума.

    Ставка уходит только приемлемой ТК1; диалог с ТК3 закрыт без контрпредложения.
    """
    sim, cargo = _sim(engine, price=12_500, carriers=("ТК1", "ТК3"))
    sim._settle()
    first = {offer.carrier_id: offer for offer in sim.offers.values() if offer.round == 1}
    away = sim._trip_cost(cargo, "ТК3", sim._empty_km("kzn", cargo.origin))
    ceiling = offer_rate(12_500, 10)
    assert first["ТК1"].counter_rate_rub == 11_200
    assert first["ТК3"].counter_rate_rub == minimum_rate(away, 4)
    assert first["ТК3"].counter_rate_rub > first["ТК1"].counter_rate_rub
    assert carrier_ask_too_high(first["ТК3"].counter_rate_rub, ceiling)
    answers = {offer.carrier_id: offer.rate_rub for offer in sim.offers.values() if offer.round == 2}
    assert answers == {"ТК1": 11_200}
    negotiation = sim.negotiations[cargo.cargo_id]
    assert "ТК3" not in negotiation.queue
    assert first["ТК3"].state == "quoted"
    assert sim.bus.conversations[first["ТК3"].conversation_id].open is False


def test_unanswered_counter_blocks_the_margin_cut_and_the_deal_closes(engine: WorldEngine) -> None:
    sim, cargo = _sim(engine, price=12_500, carriers=("ТК1", "ТК3"))
    start = engine.clock.now
    sim._settle()
    negotiation = sim.negotiations[cargo.cargo_id]
    assert negotiation.pending_cut is False and negotiation.next_round_at is None

    sim.run_until(start + timedelta(minutes=29))
    deal = sim.deals[cargo.cargo_id]
    assert deal.carrier_id == "ТК1" and deal.carrier_rate_rub == 11_200
    assert sim.negotiations[cargo.cargo_id].margin_pct == 15
    assert max(offer.round for offer in sim.offers.values()) == 2


def _rising(engine: WorldEngine, *, created_at, price: float) -> tuple[WorldSim, object]:
    sim = WorldSim(engine, quoted_ceiling(engine, 20_000), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    cargo = _cargo(
        engine.clock.now,
        cargo_id="C-CNT",
        created_at=created_at,
        price_rub=price,
        ladder=Ladder(average_rub=10_000, step_pct=5, start_rub=price, ceiling_rub=20_000),
    )
    sim.add_cargo(cargo)
    return sim, cargo


def _cargo_offers(sim: WorldSim) -> list[tuple[object, int]]:
    return [
        (message.sim_at, message.envelope["rate_rub"])
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "offer" and message.envelope["cargo_id"] == "C-CNT"
    ]


def test_counter_rate_goes_out_once_the_cargo_price_makes_it_acceptable(engine: WorldEngine) -> None:
    """Разрыв > 10 % — без потолка сразу; точная встречная уходит, когда потолок дорос."""
    start = engine.clock.now
    sim, cargo = _rising(engine, created_at=start, price=10_000)
    sim._settle()
    assert sim.offers["O-C-CNT-1-1"].counter_rate_rub == 11_200
    assert [rate for _at, rate in _cargo_offers(sim)] == []

    sim.run_until(start + timedelta(hours=8))
    assert [rate for _at, rate in _cargo_offers(sim)] == [11_200]
    assert _cargo_offers(sim)[-1][0] == start + timedelta(hours=5)
    assert sim.deals[cargo.cargo_id].carrier_rate_rub == 11_200


def test_round_rate_does_not_jump_over_a_known_counter_rate(engine: WorldEngine) -> None:
    """Когда потолок дорос до известной встречной, уходит она, а не ступень маржи выше неё."""
    start = engine.clock.now
    sim, cargo = _rising(
        engine,
        created_at=subtract_work(start, 30 * 60, day_start=engine.scenario.day_start, day_end=engine.scenario.day_end),
        price=12_000,
    )
    sim._settle()
    assert sim.offers["O-C-CNT-1-1"].counter_rate_rub == 11_200
    # В пределах 10 % выше потолка — сначала максимум, не ступень маржи.
    assert [rate for _at, rate in _cargo_offers(sim)] == [10_800]

    sim.run_until(start + timedelta(hours=4))
    rates = [rate for _at, rate in _cargo_offers(sim)]
    assert rates[0] == 10_800
    assert rates[-1] == 11_200
    assert sim.deals[cargo.cargo_id].carrier_rate_rub == 11_200


def test_counter_rate_is_remembered_after_a_no_truck_answer(engine: WorldEngine) -> None:
    sim, cargo = _sim(engine, price=12_500)
    sim._settle()
    negotiation = sim.negotiations[cargo.cargo_id]
    counter = next(offer for offer in sim.offers.values() if offer.round == 2)
    assert counter.rate_rub == 11_200
    sim._decline(counter, "no_truck")

    cargo.price_rub = 13_000
    sim._send_round("Эксп1", cargo, negotiation)
    assert [rate for _at, rate in _cargo_offers(sim)][-1] == 11_200


def test_counter_is_marked_sent_only_when_the_dialog_actually_opens(engine: WorldEngine) -> None:
    sim, cargo = _sim(engine, price=10_000)
    sim._settle()
    negotiation = sim.negotiations[cargo.cargo_id]
    sim._send_round("Эксп1", cargo, negotiation)
    assert "ТК1" not in negotiation.offered

    limit = engine.scenario.policy.open_dialogs_max
    fillers = [
        sim.bus.start(forwarder_id="Эксп2", carrier_id="ТК1", cargo_id=f"C-FILL-{index}", title="ETK")
        for index in range(limit - sim.bus.open_count("ТК1"))
    ]
    cargo.price_rub = 12_500
    assert sim._send_counters("Эксп1", cargo, negotiation) is False
    assert negotiation.countered == set()
    assert "ТК1" not in negotiation.offered

    sim.bus.close(fillers[0].conversation_id)
    assert sim._send_counters("Эксп1", cargo, negotiation) is True
    assert negotiation.countered == {"ТК1"}
    assert [rate for _at, rate in _cargo_offers(sim)][-1] == 11_200
