"""Отмена предварительной сделки роняет рейтинг; опрос экспедитора по грузу — по одной ТК.

Завершённая перевозка поднимает рейтинг на приращение из настроек наблюдателя.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_booking_flow import _negotiation, _ready_offer, _sim
from test_phase1_sim import _cargo, _offer
from tksim.rates.provider import GapRateProvider
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.world.engine import WorldEngine


def test_release_of_agreed_offer_drops_forwarder_rating_at_carrier(engine: WorldEngine) -> None:
    sim = _sim(engine, ("ТК1",))
    cargo = _cargo(engine.clock.now, cargo_id="C-CXL", price_rub=14_000.0)
    sim.add_cargo(cargo)
    offer = _ready_offer(sim, cargo, "o1", "ТК1", "Эксп1", 11_900)
    negotiation = _negotiation(sim, cargo, "Эксп1", {"ТК1": "o1"})
    assert sim._advance_negotiation("Эксп1", cargo, negotiation)
    sim._carriers()
    assert offer.state == "agreed"
    assert sim._rating("ТК1", "Эксп1").cancels == set()
    assert sim._score("ТК1", "Эксп1") == 0.0

    sim._send_release(offer)
    assert offer.state == "released"
    assert sim._rating("ТК1", "Эксп1").cancels == {cargo.cargo_id}
    # У ТК ещё не было своих запросов к экспедитору — score остаётся 0, но отмена записана.
    assert sim._score("ТК1", "Эксп1") == 0.0
    # Рейтинг экспедитора по ТК (запросы/готов) от его же отмены не портится.
    assert sim._rating("Эксп1", "ТК1").cancels == set()
    assert sim._rating("Эксп1", "ТК1").accepted == 1


def test_cancel_penalty_lowers_score_when_observer_has_requests(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now, cargo_id="C-PEN")
    sim.add_cargo(cargo)
    sim._on_offer("ТК1", _offer(cargo, "ask", "ТК1", 12_000), None)
    assert sim._rating("Эксп1", "ТК1").accepted == 1
    assert sim._score("Эксп1", "ТК1") == 1.0

    sim._note_cancel(canceller="ТК1", other="Эксп1", cargo_id=cargo.cargo_id)
    assert sim._rating("Эксп1", "ТК1").cancels == {cargo.cargo_id}
    assert sim._company("Эксп1").policy.cancel_rating_penalty == 1.0
    assert sim._score("Эксп1", "ТК1") == 0.0


def test_release_of_ready_does_not_count_as_cancel(engine: WorldEngine) -> None:
    sim = _sim(engine, ("ТК1",))
    cargo = _cargo(engine.clock.now, cargo_id="C-RDY", price_rub=14_000.0)
    sim.add_cargo(cargo)
    offer = _ready_offer(sim, cargo, "r1", "ТК1", "Эксп1", 11_900)
    sim._send_release(offer)
    assert offer.state == "released"
    assert sim._rating("ТК1", "Эксп1").cancels == set()
    assert sim._rating("Эксп1", "ТК1").cancels == set()


def test_forwarder_does_not_send_parallel_rate_offers_for_same_cargo(engine: WorldEngine) -> None:
    """ask_price может уйти нескольким; ставки (offer) — строго по одной."""
    sim = _sim(engine, ("ТК1", "ТК2", "ТК3"))
    cargo = _cargo(engine.clock.now, cargo_id="C-SEQ", price_rub=29_000.0)
    sim.add_cargo(cargo)
    sim._forwarders()
    negotiation = sim.negotiations[cargo.cargo_id]
    assert negotiation.price_asked and set(negotiation.offered) == {"ТК1", "ТК2", "ТК3"}
    asks = [
        message
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "ask_price" and message.envelope.get("cargo_id") == cargo.cargo_id
    ]
    assert len(asks) == 3
    assert not [
        message
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "offer" and message.envelope.get("cargo_id") == cargo.cargo_id
    ]

    sim._settle()
    rate_offers = [
        offer
        for offer in sim.offers.values()
        if offer.cargo_id == cargo.cargo_id and not offer.ask_price and offer.state in {"sent", "ready", "proposed", "agreed"}
    ]
    assert len(rate_offers) == 1
    assert rate_offers[0].carrier_id == "ТК1"
    bus_offers = [
        message
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "offer" and message.envelope.get("cargo_id") == cargo.cargo_id
    ]
    assert len(bus_offers) == 1


def test_forwarder_asks_next_carrier_after_decline(engine: WorldEngine) -> None:
    sim = _sim(engine, ("ТК1", "ТК2"))
    # Обе ТК в городе погрузки: встречная одна, выше потолка, но в пределах 10 % — уходит максимум.
    for truck in engine.trucks.values():
        if truck.company_id in {"ТК1", "ТК2"}:
            truck.city = "msk"
    cargo = _cargo(engine.clock.now, cargo_id="C-NXT", price_rub=12_000.0)
    sim.add_cargo(cargo)
    sim._settle()
    rate_offers = [
        offer
        for offer in sim.offers.values()
        if offer.cargo_id == cargo.cargo_id and not offer.ask_price
    ]
    by_carrier = {offer.carrier_id: offer for offer in rate_offers}
    assert "ТК1" in by_carrier
    assert by_carrier["ТК1"].state == "declined"
    assert "ТК2" in by_carrier
    first_at = min(
        message.sim_at
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "offer" and message.envelope.get("offer_id") == by_carrier["ТК1"].offer_id
    )
    second_at = min(
        message.sim_at
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "offer" and message.envelope.get("offer_id") == by_carrier["ТК2"].offer_id
    )
    assert first_at <= second_at


def test_carriage_delivery_bumps_counterparty_rating_by_one(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now, cargo_id="C-DLV", price_rub=40_000.0)
    sim.add_cargo(cargo)
    truck = next(item for item in engine.trucks.values() if item.company_id == "ТК1")
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    assert sim._commit(plan, kind="carriage", customer="Эксп1", rate=12_000, offer_id=None)
    assert sim._score("Эксп1", "ТК1") == 0.0
    assert sim._score("ТК1", "Эксп1") == 0.0

    engine.advance_to(plan.unload_end)
    sim._refresh()
    assert cargo.state == "delivered"
    assert sim._rating("Эксп1", "ТК1").delivered == {cargo.cargo_id}
    assert sim._rating("ТК1", "Эксп1").delivered == {cargo.cargo_id}
    assert sim._score("Эксп1", "ТК1") == 1.0
    assert sim._score("ТК1", "Эксп1") == 1.0

    # Повторная доставка того же груза счётчик не увеличивает.
    sim._deliver(cargo, plan)
    assert sim._score("Эксп1", "ТК1") == 1.0


def test_own_fleet_delivery_does_not_change_rating(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now, cargo_id="C-OWN", owner_company_id="ТК1", price_rub=40_000.0)
    sim.add_cargo(cargo)
    truck = next(item for item in engine.trucks.values() if item.company_id == "ТК1")
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    engine.advance_to(plan.unload_end)
    sim._refresh()
    assert cargo.state == "delivered"
    assert sim._rating("ТК1", "ТК1").delivered == set()
    assert sim._score("ТК1", "ТК1") == 0.0


@pytest.mark.parametrize("increment", [0.0, 0.25, 1.0, 2.0])
def test_delivery_adds_company_increment_on_top_of_request_score(engine: WorldEngine, increment: float) -> None:
    engine.scenario = replace(
        engine.scenario,
        companies=tuple(
            replace(company, policy=replace(company.policy, delivery_rating_increment=increment))
            if company.company_id == "Эксп1" else company
            for company in engine.scenario.companies
        ),
    )
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(engine.clock.now, cargo_id="C-MIX", price_rub=40_000.0)
    sim.add_cargo(cargo)
    sim._on_offer("ТК1", _offer(cargo, "ask", "ТК1", 12_000), None)
    assert sim._score("Эксп1", "ТК1") == 1.0

    truck = next(item for item in engine.trucks.values() if item.company_id == "ТК1")
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    assert sim._commit(plan, kind="carriage", customer="Эксп1", rate=12_000, offer_id=None)
    engine.advance_to(plan.unload_end)
    sim._refresh()
    assert sim._score("Эксп1", "ТК1") == 1.0 + increment
    assert sim._score("ТК1", "Эксп1") == 1.0


def test_company_page_lists_counterparty_ratings(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "web.sqlite",
        seed=4,
        autostart=False,
        settings_path=tmp_path / "system.json",
        company_settings_path=tmp_path / "companies.json",
    )
    with TestClient(app) as client:
        sim = client.app.state.session.sim
        sim._rating("Эксп1", "ТК1").asked.add("C-1")
        sim._rating("Эксп1", "ТК1").ready.add("C-1")
        sim._rating("Эксп1", "ТК1").delivered.add("C-3")
        sim._note_cancel(canceller="Эксп1", other="ТК1", cargo_id="C-2")

        forwarder = client.get("/api/companies/Эксп1").json()
        tk_row = next(row for row in forwarder["ratings"] if row["company_id"] == "ТК1")
        assert tk_row["requests"] == 1 and tk_row["accepted"] == 1 and tk_row["cancels"] == 0
        assert tk_row["delivered"] == 1
        assert tk_row["score"] == 2.0

        carrier = client.get("/api/companies/ТК1").json()
        exp_row = next(row for row in carrier["ratings"] if row["company_id"] == "Эксп1")
        assert exp_row["cancels"] == 1
        assert exp_row["requests"] == 0 and exp_row["delivered"] == 0 and exp_row["score"] == 0.0

        page = client.get("/company/Эксп1")
        assert page.status_code == 200
        assert "Рейтинг контрагентов" in page.text
        assert 'id="ratings"' in page.text
