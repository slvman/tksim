from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from tksim.rates.provider import FixtureRateProvider
from tksim.scenario import Scenario
from tksim.sim.runner import WorldSim
from tksim.world.engine import WorldEngine

FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"


def test_status_goes_to_events_not_to_bus(scenario: Scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "status.sqlite")
    try:
        sim = WorldSim(engine, FixtureRateProvider.from_path(FIXTURE), seed=4)
        open_before: dict[tuple[str, str], bool] = {}
        original = sim._emit_status

        def spy(cargo, phase):
            deal = sim.deals.get(cargo.cargo_id)
            offer = sim.offers.get(deal.offer_id) if deal is not None and deal.offer_id else None
            conversation = sim.bus.conversations.get(offer.conversation_id) if offer and offer.conversation_id else None
            if conversation is not None:
                open_before[(cargo.cargo_id, phase)] = conversation.open
            original(cargo, phase)
            if conversation is not None and phase == "picked_up":
                assert conversation.open == open_before[(cargo.cargo_id, phase)]

        sim._emit_status = spy
        sim.run_until(scenario.clock_start + timedelta(days=7))
    finally:
        engine.close()

    assert not any(
        message.envelope and message.envelope.get("type") == "status" for message in sim.bus.messages.values()
    )
    carriage = {cargo_id for cargo_id, deal in sim.deals.items() if deal.kind == "carriage"}
    assert carriage
    events = sim.status_events
    assert events
    assert {event.status for event in events} <= {"picked_up", "delivered"}
    assert {event.cargo_id for event in events} <= carriage
    assert len({(event.cargo_id, event.status) for event in events}) == len(events)
    for event in events:
        assert event.deal_id == sim.deals[event.cargo_id].deal_id
        assert event.conversation_id in sim.bus.conversations
        assert event.sim_at >= scenario.clock_start
        if event.status == "delivered":
            assert not sim.bus.conversations[event.conversation_id].open
    assert any(event.status == "delivered" for event in events)
