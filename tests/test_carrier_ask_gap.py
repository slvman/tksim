"""Разрыв ставки ТК и ставки экспедитора: строго больше 10 % — диалог без контрпредложения."""

from __future__ import annotations

from datetime import timedelta

from test_phase1_sim import _cargo
from test_unclaimed_raise import quoted_ceiling
from tksim.agents.rules import CARRIER_ASK_OVER_PCT, carrier_ask_too_high, offer_rate
from tksim.cargo.ladder import Ladder
from tksim.rates.provider import GapRateProvider
from tksim.sim.runner import WorldSim
from tksim.world.engine import WorldEngine


def _sim(engine: WorldEngine, *, price: float, carriers=("ТК1",)) -> tuple[WorldSim, object]:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim._targets = lambda forwarder_id, cargo: list(carriers)
    cargo = _cargo(
        engine.clock.now,
        cargo_id="C-GAP",
        price_rub=price,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price + 4_000),
    )
    sim.add_cargo(cargo)
    return sim, cargo


def _dialog_types(sim: WorldSim, conversation_id: str) -> list[str]:
    return [
        message.envelope["type"]
        for message in sim.bus.messages.values()
        if message.conversation_id == conversation_id and message.envelope
    ]


def test_carrier_ask_too_high_is_strict_more_than_ten_percent() -> None:
    assert CARRIER_ASK_OVER_PCT == 10.0
    assert carrier_ask_too_high(9_901, 9_000) is True
    assert carrier_ask_too_high(9_900, 9_000) is False
    assert carrier_ask_too_high(9_899, 9_000) is False


def test_ask_more_than_10pct_above_ceiling_closes_without_counter_offer(engine: WorldEngine) -> None:
    """11200 > потолка 9000 × 1.10 — своей цены нет, диалог закрыт."""
    sim, cargo = _sim(engine, price=10_000)
    sim._settle()

    ask = sim.offers["O-C-GAP-1-1"]
    ceiling = offer_rate(10_000, 10)
    assert ask.state == "quoted" and ask.counter_rate_rub == 11_200
    assert ask.counter_rate_rub > ceiling * 1.10
    assert _dialog_types(sim, ask.conversation_id) == ["ask_price", "quote"]
    assert sim.bus.conversations[ask.conversation_id].open is False
    assert not any(offer.cargo_id == cargo.cargo_id and not offer.ask_price for offer in sim.offers.values())
    assert sim.negotiations[cargo.cargo_id].counters == {"ТК1": 11_200}
    assert cargo.cargo_id not in sim.deals


def test_ask_within_10pct_above_ceiling_still_gets_ceiling_offer(engine: WorldEngine) -> None:
    """11200 ≤ потолка 10800 × 1.10 — обычный ответ максимумом экспедитора."""
    sim, cargo = _sim(engine, price=12_000)
    sim._settle()

    ask = next(offer for offer in sim.offers.values() if offer.ask_price)
    ceiling = offer_rate(12_000, 10)
    assert ask.counter_rate_rub == 11_200
    assert ceiling < ask.counter_rate_rub <= ceiling * 1.10
    maximum = next(offer for offer in sim.offers.values() if not offer.ask_price)
    assert maximum.rate_rub == ceiling
    assert "offer" in _dialog_types(sim, ask.conversation_id)


def test_ask_at_or_below_ceiling_continues_with_match(engine: WorldEngine) -> None:
    """Ставка ТК ≤ потолка — принятие встречной как раньше."""
    sim, cargo = _sim(engine, price=12_500)
    sim._settle()
    ask = sim.offers["O-C-GAP-1-1"]
    ceiling = offer_rate(12_500, 10)
    assert ask.counter_rate_rub == 11_200 <= ceiling
    assert carrier_ask_too_high(11_200, ceiling) is False
    offered = next(offer for offer in sim.offers.values() if not offer.ask_price)
    assert offered.rate_rub == 11_200


def test_high_ask_later_matches_when_ceiling_catches_up(engine: WorldEngine) -> None:
    """После закрытия из‑за разрыва встречная уходит, когда потолок дорос."""
    start = engine.clock.now
    sim = WorldSim(engine, quoted_ceiling(engine, 20_000), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    cargo = _cargo(
        engine.clock.now,
        cargo_id="C-GAP",
        price_rub=10_000,
        ladder=Ladder(average_rub=10_000, step_pct=5, start_rub=10_000, ceiling_rub=20_000),
    )
    sim.add_cargo(cargo)
    sim._settle()
    ask = sim.offers["O-C-GAP-1-1"]
    assert ask.counter_rate_rub == 11_200
    assert not any(not offer.ask_price for offer in sim.offers.values() if offer.cargo_id == cargo.cargo_id)
    assert sim.bus.conversations[ask.conversation_id].open is False

    sim.run_until(start + timedelta(hours=8))
    rates = [
        offer.rate_rub for offer in sim.offers.values() if offer.cargo_id == cargo.cargo_id and not offer.ask_price
    ]
    assert 11_200 in rates
    assert sim.deals[cargo.cargo_id].carrier_rate_rub == 11_200
