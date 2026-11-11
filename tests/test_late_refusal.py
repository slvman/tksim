"""Отказ «не успеть к погрузке» закрывает исходящие опросы этого груза этой ТК.

Рост цены заказчика отказ не снимает. Другая причина и другой груз повторяются как раньше.
Входящий вопрос самой ТК экспедитор отвечает и не начинает из-за него новый опрос.
"""

from __future__ import annotations

from datetime import timedelta

from test_phase1_sim import _cargo
from tksim.agents.rules import offer_rate
from tksim.cargo.ladder import Ladder
from tksim.labels import label
from tksim.rates.provider import GapRateProvider
from tksim.sim.runner import WorldSim
from tksim.sim.types import Offer
from tksim.world.engine import WorldEngine

LATE_CARGO = "C-LATE"
LATE_CARRIER = "ТК1"
LOW_RATE_CARRIER = "ТК2"
OTHER_REASON_CARRIER = "ТК3"
PHRASE = "не успеть к погрузке"


def _prepare(engine: WorldEngine) -> tuple[WorldSim, object]:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    # ТК2 стоит в городе погрузки: встречная без порожнего, рост цены до неё укладывается в срок груза.
    for truck in sim.engine.trucks.values():
        if truck.company_id == LOW_RATE_CARRIER:
            truck.city = "msk"
    real = sim.carrier._decide

    def decide(carrier_id: str, cargo, rate: float, *, avoid=frozenset()):
        if cargo.cargo_id == LATE_CARGO and carrier_id == LATE_CARRIER:
            return ("late", None)
        if cargo.cargo_id == LATE_CARGO and carrier_id == OTHER_REASON_CARRIER:
            return ("no_truck", None)
        return real(carrier_id, cargo, rate, avoid=avoid)

    sim.carrier._decide = decide  # type: ignore[method-assign]
    plans = sim.carrier._ranked_plans

    def ranked(carrier_id: str, cargo):
        # Схема спрашивает «Успевает к погрузке?» по планам машин; причину отказа называет `_decide`.
        if cargo.cargo_id == LATE_CARGO and carrier_id in {LATE_CARRIER, OTHER_REASON_CARRIER}:
            return []
        return plans(carrier_id, cargo)

    sim.carrier._ranked_plans = ranked  # type: ignore[method-assign]
    now = engine.clock.now
    # 12 000: встречная ТК2 выше потолка, но в пределах 10 % — уходит максимум и low_rate для среза маржи.
    cargo = _cargo(
        now,
        cargo_id=LATE_CARGO,
        price_rub=12_000,
        ladder=Ladder(average_rub=10_000, step_pct=5, start_rub=12_000, ceiling_rub=40_000),
    )
    sim.add_cargo(cargo)
    return sim, cargo


def _outbound(sim: WorldSim, cargo_id: str, carrier_id: str) -> list:
    return [
        message
        for message in sim.bus.messages.values()
        if message.envelope
        and message.envelope.get("type") in {"ask_price", "offer"}
        and message.envelope.get("cargo_id") == cargo_id
        and message.sender == "Эксп1"
        and message.recipient == carrier_id
    ]


def _ids(sim: WorldSim, cargo_id: str, carrier_id: str) -> list[str]:
    return [message.message_id for message in _outbound(sim, cargo_id, carrier_id)]


def _offer_for(sim: WorldSim, carrier_id: str) -> Offer:
    return next(
        offer
        for offer in sim.offers.values()
        if offer.cargo_id == LATE_CARGO and offer.carrier_id == carrier_id and offer.ask_price
    )


def test_phrase_in_the_code_is_the_late_reason() -> None:
    assert label("late") == PHRASE


def test_rate_rise_does_not_reoffer_after_late_but_other_refusals_retry(engine: WorldEngine) -> None:
    sim, cargo = _prepare(engine)
    start = engine.clock.now
    sim._settle()

    late = _offer_for(sim, LATE_CARRIER)
    assert late.state == "declined" and late.reason == "late"
    decline = next(
        message
        for message in sim.bus.messages.values()
        if message.envelope
        and message.envelope.get("type") == "decline"
        and message.envelope.get("offer_id") == late.offer_id
    )
    assert decline.sender == LATE_CARRIER
    assert PHRASE in decline.text

    low = _offer_for(sim, LOW_RATE_CARRIER)
    counter = low.counter_rate_rub
    ceiling = offer_rate(12_000, 10)
    assert counter is not None and ceiling < counter <= ceiling * 1.10
    missed = _offer_for(sim, OTHER_REASON_CARRIER)
    assert missed.state == "declined" and missed.reason == "no_truck"

    late_sent = _ids(sim, LATE_CARGO, LATE_CARRIER)
    assert [message.envelope["type"] for message in _outbound(sim, LATE_CARGO, LATE_CARRIER)] == ["ask_price"]

    sim.run_until(start + timedelta(minutes=31))
    assert _ids(sim, LATE_CARGO, LATE_CARRIER) == late_sent
    retried = [message.envelope["type"] for message in _outbound(sim, LATE_CARGO, OTHER_REASON_CARRIER)]
    assert retried[0] == "ask_price" and "offer" in retried

    floor = sim._company("Эксп1").policy.margin_floor_pct
    hour = next(
        step
        for step in range(1, 40)
        if offer_rate(cargo.ladder.price_after(step), floor) >= counter
    )
    sim.run_until(start + timedelta(hours=hour))
    assert cargo.price_rub > 12_000
    assert _ids(sim, LATE_CARGO, LATE_CARRIER) == late_sent
    rates = [
        message.envelope["rate_rub"]
        for message in _outbound(sim, LATE_CARGO, LOW_RATE_CARRIER)
        if message.envelope["type"] == "offer"
    ]
    assert counter in rates
    assert rates[0] < counter
    engine.audit()


def test_another_cargo_is_still_offered_to_the_same_carrier(engine: WorldEngine) -> None:
    sim, _late_cargo = _prepare(engine)
    sim._settle()
    late_sent = _ids(sim, LATE_CARGO, LATE_CARRIER)
    assert late_sent

    other = _cargo(
        engine.clock.now,
        cargo_id="C-OTHER",
        price_rub=12_500,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=12_500, ceiling_rub=16_000),
    )
    sim.add_cargo(other)
    sim._settle()

    assert _ids(sim, LATE_CARGO, LATE_CARRIER) == late_sent
    sent = [message.envelope["type"] for message in _outbound(sim, "C-OTHER", LATE_CARRIER)]
    assert "ask_price" in sent
    assert any(
        offer.cargo_id == "C-OTHER" and offer.carrier_id == LATE_CARRIER and offer.reason != "late"
        for offer in sim.offers.values()
    )


def test_carrier_request_after_late_is_answered_without_a_new_offer(engine: WorldEngine) -> None:
    sim, cargo = _prepare(engine)
    start = engine.clock.now
    sim._settle()
    offer = _offer_for(sim, LATE_CARRIER)
    assert offer.reason == "late"
    sent = _ids(sim, LATE_CARGO, LATE_CARRIER)

    conversation_id = sim.carrier._reopen(offer)
    assert conversation_id
    sim._post_message(
        conversation_id=conversation_id,
        sender=LATE_CARRIER,
        recipient="Эксп1",
        text=f"Груз {cargo.cargo_id} ещё в силе? Какая ставка?",
        envelope={
            "run": sim.engine.run_id,
            "type": "round_ask",
            "round_id": "ТК1:inbound:C-LATE",
            "offer_id": offer.offer_id,
            "cargo_id": cargo.cargo_id,
        },
    )
    assert sim._forwarder_inbox("Эксп1")

    answers = [
        message
        for message in sim.bus.messages.values()
        if message.envelope
        and message.envelope.get("type") == "round_answer"
        and message.envelope.get("cargo_id") == cargo.cargo_id
        and message.recipient == LATE_CARRIER
    ]
    assert len(answers) == 1
    assert answers[0].sender == "Эксп1"
    assert cargo.cargo_id in answers[0].text
    assert _ids(sim, LATE_CARGO, LATE_CARRIER) == sent

    sim._forwarders()
    sim.run_until(start + timedelta(minutes=1))
    assert _ids(sim, LATE_CARGO, LATE_CARRIER) == sent
    assert [
        message
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "round_answer" and message.recipient == LATE_CARRIER
    ] == answers
