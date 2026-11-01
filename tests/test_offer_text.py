from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from pathlib import Path

from tksim.bus.envelope import PREFIX, parse
from tksim.rates.provider import FixtureRateProvider
from tksim.scenario import Scenario
from tksim.sim.runner import WorldSim, _money
from tksim.world.engine import WorldEngine

ENVELOPE_FIELDS = {
    "run", "type", "offer_id", "cargo_id", "forwarder_id", "from", "to",
    "weight_t", "load_from", "load_to", "deliver_by", "rate_rub", "round",
}


def _run(scenario: Scenario, tmp_path) -> WorldSim:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "offers.sqlite")
    try:
        provider = FixtureRateProvider.from_path(Path(__file__).parent / "fixtures" / "average_prices_demo.json")
        sim = WorldSim(engine, provider, seed=4)
        sim.run_until(scenario.clock_start + timedelta(days=3))
    finally:
        engine.close()
    return sim


def _human(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.startswith(PREFIX))


def test_follow_up_offers_carry_only_the_change(scenario: Scenario, tmp_path) -> None:
    sim = _run(scenario, tmp_path)
    offers = defaultdict(list)
    for message in sim.bus.messages.values():
        if message.envelope and message.envelope.get("type") == "offer":
            offers[message.conversation_id].append(message)
    repeated = {key: rows for key, rows in offers.items() if len(rows) >= 2}
    assert repeated

    for rows in repeated.values():
        first, later = rows[0], rows[1:]
        cargo_id = first.envelope["cargo_id"]
        origin = sim.engine.scenario.city(first.envelope["from"]).name
        dest = sim.engine.scenario.city(first.envelope["to"]).name
        head = _human(first.text)
        assert cargo_id in head and f"{origin} → {dest}" in head
        assert f"{_money(first.envelope['rate_rub'])} ₽" in head

        previous = first
        for message in later:
            text = _human(message.text)
            assert cargo_id not in text
            assert origin not in text and dest not in text
            assert f"{_money(message.envelope['rate_rub'])} ₽" in text
            if message.envelope["rate_rub"] != previous.envelope["rate_rub"]:
                assert f"было {_money(previous.envelope['rate_rub'])} ₽" in text
            previous = message

        for message in rows:
            assert ENVELOPE_FIELDS <= set(message.envelope)
            assert message.envelope["cargo_id"] == cargo_id
            assert parse(message.text) == message.envelope


def test_replies_have_no_offer_ids(scenario: Scenario, tmp_path) -> None:
    sim = _run(scenario, tmp_path)
    seen = set()
    kinds = {"ready", "decline", "propose_deal", "deal_confirm", "scheduled", "release"}
    for message in sim.bus.messages.values():
        if message.envelope and message.envelope.get("type") in kinds:
            text = _human(message.text)
            assert message.envelope["offer_id"] not in text
            assert parse(message.text) == message.envelope
            seen.add(message.envelope["type"])
    assert {"ready", "decline", "propose_deal", "deal_confirm", "scheduled"} <= seen


def test_booking_dialog_texts(scenario: Scenario, tmp_path) -> None:
    sim = _run(scenario, tmp_path)
    by_type = defaultdict(list)
    for message in sim.bus.messages.values():
        if message.envelope:
            by_type[message.envelope["type"]].append(message)
    for message in by_type["ready"]:
        envelope = message.envelope
        assert _human(message.text).startswith(f"Готов, машина {envelope['truck_id']}, подача ")
        assert {"truck_id", "eta_pickup", "rate_rub"} <= set(envelope)
    for message in by_type["propose_deal"]:
        assert _human(message.text) == f"Предлагаю заключить сделку по ставке {_money(message.envelope['rate_rub'])} ₽."
    for message in by_type["deal_confirm"]:
        assert _human(message.text).startswith("Подтверждаю перевозку")
    for message in by_type["scheduled"]:
        deal_id = message.envelope["deal_id"]
        assert _human(message.text) == f"Рейс назначен, сделка {deal_id}."
        assert any(deal.deal_id == deal_id for deal in sim.deals.values())
    for message in by_type["release"]:
        assert _human(message.text) == "Снимаю."
