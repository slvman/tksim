"""Входящее сообщение не остаётся без ответа, если груз уже забрали или сняли.

Окно сбора и пауза ради выгодного диалога здесь не проверяются: пока груз свободен,
молчание там по схеме.
"""

from __future__ import annotations

from test_phase1_sim import _cargo
from tksim.bus.envelope import render
from tksim.rates.provider import GapRateProvider
from tksim.sim.runner import WorldSim
from tksim.sim.types import Deal, Offer
from tksim.world.engine import WorldEngine


def _sim(engine: WorldEngine) -> WorldSim:
    return WorldSim(engine, GapRateProvider(), seed=3)


def _dialog(sim: WorldSim, cargo_id: str, carrier_id: str = "ТК1"):
    dialog = sim.bus.start(
        forwarder_id="Эксп1",
        carrier_id=carrier_id,
        cargo_id=cargo_id,
        title=cargo_id,
    )
    assert dialog is not None
    return dialog


def _kinds(sim: WorldSim, conversation_id: str) -> list[str]:
    return [
        message.envelope["type"]
        for message in sim.bus.messages_in(conversation_id)
        if message.envelope is not None
    ]


def _deliver_ask(sim: WorldSim, cargo_id: str, offer_id: str, carrier_id: str = "ТК1") -> str:
    dialog = _dialog(sim, cargo_id, carrier_id)
    envelope = {
        "run": sim.engine.run_id,
        "type": "ask_price",
        "offer_id": offer_id,
        "cargo_id": cargo_id,
        "forwarder_id": "Эксп1",
        "round": 1,
    }
    sim._post_message(
        conversation_id=dialog.conversation_id,
        sender="Эксп1",
        recipient=carrier_id,
        text=render(f"Груз {cargo_id}, какая ставка на перевозку?", envelope),
        envelope=envelope,
    )
    return dialog.conversation_id


def _assert_no_truck(sim: WorldSim, conversation_id: str, offer_id: str) -> None:
    offer = sim.offers[offer_id]
    assert offer.state == "declined" and offer.reason == "no_truck"
    assert _kinds(sim, conversation_id)[-1] == "decline"
    decline = sim.bus.messages_in(conversation_id)[-1]
    assert decline.envelope is not None and decline.envelope["reason"] == "no_truck"
    assert "Отказ: нет машины." in decline.text
    assert sim.bus.conversations[conversation_id].open is False


def test_ask_price_refuses_when_the_cargo_was_taken_before_it_was_read(engine: WorldEngine) -> None:
    """Как local-2185: запрос цены доставлен, груз в том же проходе уже назначен."""
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, cargo_id="C-0251")
    sim.add_cargo(cargo)
    conversation_id = _deliver_ask(sim, cargo.cargo_id, "O-C-0251-1-687", "ТК2")
    cargo.state = "assigned"
    assert sim._read_inbox("ТК2")
    _assert_no_truck(sim, conversation_id, "O-C-0251-1-687")
    assert "C-0251" in sim._rating("Эксп1", "ТК2").asked
    # Повтор того же запроса второго отказа не пишет.
    assert not sim._on_ask_price(
        "ТК2",
        {
            "run": sim.engine.run_id,
            "type": "ask_price",
            "offer_id": "O-C-0251-1-687",
            "cargo_id": cargo.cargo_id,
            "forwarder_id": "Эксп1",
        },
        conversation_id,
    )
    assert _kinds(sim, conversation_id).count("decline") == 1


def test_ask_price_refuses_when_the_cargo_is_withdrawn_or_missing(engine: WorldEngine) -> None:
    sim = _sim(engine)
    expired = _cargo(engine.clock.now, cargo_id="C-GONE", state="expired", close_reason="expired")
    sim.add_cargo(expired)
    gone = _deliver_ask(sim, expired.cargo_id, "O-gone")
    assert sim._read_inbox("ТК1")
    _assert_no_truck(sim, gone, "O-gone")

    missing = _deliver_ask(sim, "C-MISSING", "O-missing")
    assert sim._read_inbox("ТК1")
    _assert_no_truck(sim, missing, "O-missing")


def test_ask_price_refuses_when_a_deal_exists_even_if_the_state_lags(engine: WorldEngine) -> None:
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, cargo_id="C-DEAL")
    sim.add_cargo(cargo)
    sim.deals[cargo.cargo_id] = Deal(
        deal_id="D-1",
        cargo_id=cargo.cargo_id,
        kind="own_fleet",
        customer_id="ТК2",
        carrier_id="ТК2",
        truck_id="ТК2-1",
        offer_id=None,
        customer_price_rub=cargo.price_rub,
        carrier_rate_rub=cargo.price_rub,
        vat_basis="without_vat",
        created_at=engine.clock.now,
    )
    conversation_id = _deliver_ask(sim, cargo.cargo_id, "O-deal")
    assert sim._read_inbox("ТК1")
    _assert_no_truck(sim, conversation_id, "O-deal")


def test_named_rate_refuses_when_the_cargo_is_missing(engine: WorldEngine) -> None:
    sim = _sim(engine)
    conversation_id = _dialog(sim, "C-NONE").conversation_id
    assert sim._on_offer(
        "ТК1",
        {
            "run": sim.engine.run_id,
            "type": "offer",
            "offer_id": "O-none",
            "cargo_id": "C-NONE",
            "forwarder_id": "Эксп1",
            "rate_rub": 12_000,
            "round": 1,
        },
        conversation_id,
    )
    _assert_no_truck(sim, conversation_id, "O-none")


def test_proposal_refuses_when_the_cargo_is_already_taken(engine: WorldEngine) -> None:
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, cargo_id="C-PROP")
    sim.add_cargo(cargo)
    dialog = _dialog(sim, cargo.cargo_id)
    offer = Offer(
        offer_id="O-prop",
        cargo_id=cargo.cargo_id,
        forwarder_id="Эксп1",
        carrier_id="ТК1",
        round=1,
        rate_rub=12_000,
        state="proposed",
        conversation_id=dialog.conversation_id,
    )
    sim.offers[offer.offer_id] = offer
    cargo.state = "assigned"
    assert sim._on_propose("ТК1", {"offer_id": offer.offer_id})
    _assert_no_truck(sim, dialog.conversation_id, offer.offer_id)


def test_deferred_rate_refuses_when_the_cargo_is_taken_after_the_question(engine: WorldEngine) -> None:
    """Вопрос по плечу уже закрыт: отложенная ставка не остаётся в sent без ответа."""
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, cargo_id="C-WAIT")
    sim.add_cargo(cargo)
    dialog = _dialog(sim, cargo.cargo_id)
    offer = Offer(
        offer_id="O-wait",
        cargo_id=cargo.cargo_id,
        forwarder_id="Эксп1",
        carrier_id="ТК1",
        round=1,
        rate_rub=12_000,
        state="sent",
        conversation_id=dialog.conversation_id,
    )
    sim.offers[offer.offer_id] = offer
    cargo.state = "expired"
    sim.carrier._waiting_offers.append(offer.offer_id)
    assert sim.carrier._release_waiting_offers("ТК1")
    _assert_no_truck(sim, dialog.conversation_id, offer.offer_id)
    assert sim.carrier._waiting_offers == []


def test_single_trip_after_a_failed_pair_refuses_when_the_cargo_is_taken(engine: WorldEngine) -> None:
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, cargo_id="C-SOLO")
    sim.add_cargo(cargo)
    dialog = _dialog(sim, cargo.cargo_id)
    offer = Offer(
        offer_id="O-solo",
        cargo_id=cargo.cargo_id,
        forwarder_id="Эксп1",
        carrier_id="ТК1",
        round=1,
        rate_rub=12_000,
        state="sent",
        conversation_id=dialog.conversation_id,
    )
    sim.offers[offer.offer_id] = offer
    cargo.state = "assigned"
    assert sim.carrier._finish_single(offer)
    _assert_no_truck(sim, dialog.conversation_id, offer.offer_id)
