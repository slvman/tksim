from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from pathlib import Path

from tksim.bus.envelope import PREFIX, parse
from tksim.rates.provider import FixtureRateProvider
from tksim.scenario import Scenario
from tksim.sim.runner import WorldSim, _money
from tksim.world.engine import WorldEngine

OFFER_FIELDS = {
    "run", "type", "offer_id", "cargo_id", "forwarder_id", "from", "to",
    "weight_t", "rate_rub", "round",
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
    threads = defaultdict(list)
    for message in sim.bus.messages.values():
        if message.envelope and message.envelope.get("type") in {"ask_price", "offer"}:
            threads[message.conversation_id].append(message)
    repeated = {key: rows for key, rows in threads.items() if len(rows) >= 2}
    assert repeated

    for rows in repeated.values():
        first, later = rows[0], rows[1:]
        cargo_id = first.envelope["cargo_id"]
        origin = sim.engine.scenario.city(first.envelope["from"]).name
        dest = sim.engine.scenario.city(first.envelope["to"]).name
        head = _human(first.text)
        assert cargo_id in head and f"{origin} → {dest}" in head
        opening = _money(first.envelope["rate_rub"])
        assert f"{opening} ₽" in head and head.count(f"{opening} ₽") == 1
        assert OFFER_FIELDS <= set(first.envelope)
        if first.envelope["type"] == "ask_price":
            assert "Какая ставка на перевозку?" in head
            assert "погрузка до " in head
            assert "моя ставка" in head

        spoken = {int(first.envelope["rate_rub"])}
        previous = first
        for message in later:
            text = _human(message.text)
            assert message.envelope["type"] == "offer"
            assert cargo_id not in text
            assert origin not in text and dest not in text
            amount = int(message.envelope["rate_rub"])
            token = f"{_money(amount)} ₽"
            if amount in spoken:
                assert token not in text
                assert text == "Ставка уже названа."
            else:
                assert token in text
                if previous.envelope.get("type") == "ask_price" or "rate_rub" not in previous.envelope:
                    assert text.startswith("Моя ставка ")
                elif amount != int(previous.envelope["rate_rub"]):
                    assert text.startswith("Новая ставка ")
                    assert "было" not in text
                spoken.add(amount)
            assert OFFER_FIELDS <= set(message.envelope)
            previous = message

        for message in rows:
            assert message.envelope["cargo_id"] == cargo_id
            assert parse(message.text) == message.envelope


def test_replies_have_no_offer_ids(scenario: Scenario, tmp_path) -> None:
    sim = _run(scenario, tmp_path)
    seen = set()
    kinds = {"ask_price", "quote", "ready", "decline", "propose_deal", "deal_confirm", "scheduled", "release"}
    for message in sim.bus.messages.values():
        if message.envelope and message.envelope.get("type") in kinds:
            text = _human(message.text)
            assert message.envelope["offer_id"] not in text
            assert parse(message.text) == message.envelope
            seen.add(message.envelope["type"])
    assert {"ask_price", "quote", "ready", "decline", "propose_deal", "deal_confirm", "scheduled"} <= seen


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
            rate_token = f"{_money(message.envelope['rate_rub'])} ₽"
            text = _human(message.text)
            conversation = sim.bus.conversations[message.conversation_id]
            earlier = [
                _human(item.text)
                for item in sim.bus.messages.values()
                if item.conversation_id == message.conversation_id
                and item.sender == message.sender
                and item.seq < message.seq
            ]
            # Ставку в тексте не повторяет экспедитор. Предложение ТК в круге ставку называет.
            if message.sender == conversation.forwarder_id and any(rate_token in item for item in earlier):
                assert text == "Предлагаю заключить сделку."
                assert rate_token not in text
            else:
                assert text == f"Предлагаю заключить сделку по ставке {rate_token}."
    for message in by_type["deal_confirm"]:
        assert _human(message.text).startswith("Подтверждаю перевозку")
    for message in by_type["scheduled"]:
        deal_id = message.envelope["deal_id"]
        assert _human(message.text) == f"Рейс назначен, сделка {deal_id}."
        assert any(deal.deal_id == deal_id for deal in sim.deals.values())
    for message in by_type["release"]:
        assert _human(message.text) == "Снимаю."
