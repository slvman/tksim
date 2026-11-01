from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from tksim.rates.provider import FixtureRateProvider
from tksim.scenario import Scenario
from tksim.sim.runner import WorldSim
from tksim.world.engine import WorldEngine

FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"


def test_no_trip_notices_and_deal_dialog_closes_on_delivery(scenario: Scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "status.sqlite")
    try:
        sim = WorldSim(engine, FixtureRateProvider.from_path(FIXTURE), seed=4)
        sim.run_until(scenario.clock_start + timedelta(days=7))
    finally:
        engine.close()

    assert not hasattr(sim, "status_events")
    assert not any(
        message.envelope and message.envelope.get("type") in {"status", "picked_up", "delivered"}
        for message in sim.bus.messages.values()
    )
    delivered = [
        deal
        for deal in sim.deals.values()
        if deal.kind == "carriage" and sim.cargos[deal.cargo_id].state == "delivered"
    ]
    assert delivered
    for deal in delivered:
        offer = sim.offers[deal.offer_id]
        assert not sim.bus.conversations[offer.conversation_id].open
        assert any(entry.cargo_id == deal.cargo_id and entry.recognized for entry in sim.ledger)
