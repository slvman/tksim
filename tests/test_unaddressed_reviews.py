"""Сценарии пропущенных замечаний Codex в PR #94–#168."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from test_carrier_algorithm import _relink, _use
from test_carrier_ask_gap import _sim as _gap_sim
from test_phase1_sim import _cargo
from test_round_trip_memory import _back, _envelopes, _offer_to, _out, _propose, _sim
from tksim.agents.rules import combined_margin_clears, minimum_combined_rate
from tksim.algorithm import default_document
from tksim.sim.planner import plan_trip
from tksim.sim.types import Negotiation, Offer
from tksim.web.settings import SystemSettings, load_system_settings


def test_counter_capped_round_reports_the_effective_margin(engine):
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, price_rub=20_000)
    sim.add_cargo(cargo)
    sim._targets = lambda *_: ["ТК1", "ТК2"]
    negotiation = Negotiation("Эксп1", 20, price_asked=True, counters={"ТК2": 11_200})
    sim.forwarder._send_round("Эксп1", cargo, negotiation)
    offer = _envelopes(sim, "offer")[0]
    assert offer["rate_rub"] == 11_200
    assert offer["margin_rub"] == 8_800
    assert offer["margin_pct"] == 44
    assert offer["rate_basis"] == "counter"


def test_high_ask_stays_closed_when_the_gap_shrinks_without_full_cover(engine):
    sim, cargo = _gap_sim(engine, price=10_000)
    sim._settle()
    ask = next(iter(sim.offers.values()))
    cargo.price_rub = 11_500
    assert not sim.forwarder._send_counters("Эксп1", cargo, sim.negotiations[cargo.cargo_id])
    assert not _envelopes(sim, "offer")
    assert not sim.bus.conversations[ask.conversation_id].open
    cargo.price_rub = 12_500
    assert sim.forwarder._send_counters("Эксп1", cargo, sim.negotiations[cargo.cargo_id])
    assert _envelopes(sim, "offer")[-1]["rate_rub"] == 11_200


def test_affordable_counter_does_not_wait_for_the_next_round(engine):
    sim, cargo = _gap_sim(engine, price=12_500)
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo.cargo_id, title="test")
    offer = Offer(
        "old",
        cargo.cargo_id,
        "Эксп1",
        "ТК1",
        1,
        8_000,
        "declined",
        reason="low_rate",
        counter_rate_rub=11_200,
        conversation_id=dialog.conversation_id,
    )
    sim.offers[offer.offer_id] = offer
    negotiation = Negotiation(
        "Эксп1", 10, offered={"ТК1": "old"}, price_asked=True, next_round_at=engine.clock.now + timedelta(hours=2)
    )
    assert sim.forwarder._advance_negotiation("Эксп1", cargo, negotiation)
    assert _envelopes(sim, "offer")[-1]["rate_rub"] == 11_200


def test_rival_profit_ignores_a_partner_that_cannot_be_loaded_in_time(engine):
    engine.scenario = replace(engine.scenario, cargo=replace(engine.scenario.cargo, expire_days=1))
    sim = _sim(engine)
    cargo = _out(engine.clock.now)
    partner = _back(
        engine.clock.now - timedelta(days=1) + timedelta(hours=1),
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=100_000,
    )
    sim.add_cargo(cargo)
    sim.add_cargo(partner)
    offer = Offer("rival", cargo.cargo_id, "Эксп1", "ТК1", 1, 12_000, "ready", truck_id="ТК1-1")
    plan = plan_trip(engine, engine.trucks["ТК1-1"], cargo)
    assert plan is not None
    assert not sim.carrier._fits_after(engine.trucks["ТК1-1"], plan, partner)
    # Выгода диалога — на машино-день: 2 000 ₽ одного рейса на его длительность, без пары.
    days = (plan.unload_end - engine.clock.now).total_seconds() / 86400
    assert sim.carrier._rival_profit(offer, "ТК1-1") == pytest.approx(2_000 / days)


def test_two_candidates_compare_the_same_booked_round_profit(engine):
    sim = _sim(engine)
    first = _out(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=20_000)
    sim.add_cargo(first)
    plan = plan_trip(engine, engine.trucks["ТК1-1"], first)
    assert plan is not None
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    offers = []
    for index, rate in enumerate((15_000, 17_000)):
        cargo = _back(engine.clock.now, cargo_id=f"C-{index}")
        sim.add_cargo(cargo)
        offer = Offer(f"o{index}", cargo.cargo_id, "Эксп1", "ТК1", 1, rate, "ready", truck_id="ТК1-1")
        sim.offers[offer.offer_id] = offer
        sim._engaged.add(offer.offer_id)
        offers.append(offer)
    assert sim.carrier._rival(offers[0], "ТК1-1", 5_000, patient=True) is offers[1]
    assert sim.carrier._rival(offers[1], "ТК1-1", 7_000, patient=True) is None


def test_confirmed_fallback_secures_the_dependent_own_leg(engine):
    sim = _sim(engine)
    cargo = _out(engine.clock.now)
    _offer_to(sim, cargo, "remembered", "ТК1", 9_000)
    partner = _back(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=14_000)
    sim.add_cargo(partner)
    assert sim.carrier._propose_confirmed_solo("ТК1", "remembered", 9_000)
    assert set(sim.deals) == {cargo.cargo_id, partner.cargo_id}
    a, b = sim.deals[cargo.cargo_id], sim.deals[partner.cargo_id]
    assert a.truck_id == b.truck_id
    assert a.pair_cargo_id == b.cargo_id and b.pair_cargo_id == a.cargo_id


def _pair_ready(engine, *, hours_ago: float | None):
    """Запомненная ставка, с которой круг уже собирается. hours_ago — возраст опроса; None — метки нет."""
    sim = _sim(engine)
    cargo = _out(engine.clock.now)
    _offer_to(sim, cargo, "remembered", "ТК1", 9_000)
    partner = _back(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=14_000)
    sim.add_cargo(partner)
    if hours_ago is not None:
        sim.carrier._rate_at[("ТК1", "remembered")] = engine.clock.now - timedelta(hours=hours_ago)
    return sim


def test_stale_inquiry_asks_the_rate_instead_of_proposing(engine):
    sim = _pair_ready(engine, hours_ago=2)
    asks = len(_envelopes(sim, "round_ask"))
    deals = len(_envelopes(sim, "propose_deal"))
    assert not sim.carrier._propose_confirmed_solo("ТК1", "remembered", 9_000)
    assert sim.deals == {}
    assert len(_envelopes(sim, "propose_deal")) == deals
    sent = _envelopes(sim, "round_ask")
    assert len(sent) == asks + 1
    assert sent[-1]["offer_id"] == "remembered"
    assert sent[-1]["cargo_id"] == "C-OUT"
    # Тот же момент: второй опрос не уходит, старая цифра сделкой не становится.
    assert not sim.carrier._propose_confirmed_solo("ТК1", "remembered", 9_000)
    assert len(_envelopes(sim, "round_ask")) == asks + 1
    assert sim.deals == {}


def test_fresh_inquiry_still_proposes_the_deal(engine):
    sim = _pair_ready(engine, hours_ago=0)
    asks = len(_envelopes(sim, "round_ask"))
    assert sim.carrier._propose_confirmed_solo("ТК1", "remembered", 9_000)
    assert sim.deals
    assert len(_envelopes(sim, "round_ask")) == asks


def test_inquiry_at_the_threshold_is_still_fresh(engine):
    sim = _pair_ready(engine, hours_ago=1)
    asks = len(_envelopes(sim, "round_ask"))
    assert sim.carrier._propose_confirmed_solo("ТК1", "remembered", 9_000)
    assert sim.deals
    assert len(_envelopes(sim, "round_ask")) == asks


def test_zero_hours_asks_before_every_deal_except_this_moment(engine):
    engine.scenario = replace(
        engine.scenario,
        companies=tuple(
            replace(company, rate_refresh_hours=0) if company.company_id == "ТК1" else company
            for company in engine.scenario.companies
        ),
    )
    fresh = _pair_ready(engine, hours_ago=0)
    assert fresh.carrier._propose_confirmed_solo("ТК1", "remembered", 9_000)
    assert fresh.deals
    stale = _pair_ready(engine, hours_ago=1 / 3600)
    asks = len(_envelopes(stale, "round_ask"))
    assert not stale.carrier._propose_confirmed_solo("ТК1", "remembered", 9_000)
    assert stale.deals == {}
    assert len(_envelopes(stale, "round_ask")) == asks + 1


def test_stale_rate_is_not_polled_until_a_deal_is_ready(engine):
    sim = _sim(engine)
    cargo = _out(engine.clock.now)
    _offer_to(sim, cargo, "remembered", "ТК1", 1)
    sim.carrier._rate_at[("ТК1", "remembered")] = engine.clock.now - timedelta(hours=5)
    asks = len(_envelopes(sim, "round_ask"))
    assert not sim.carrier._propose_confirmed_solo("ТК1", "remembered", 1)
    assert len(_envelopes(sim, "round_ask")) == asks
    assert _envelopes(sim, "propose_deal") == []


def test_round_check_followed_by_decline_does_not_book(engine):
    document = default_document()
    _relink(document, "leg", "yes", "leg_no")
    _use(engine, "ТК1", document)
    sim = _sim(engine)
    sim.add_cargo(_out(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=7_001))
    _offer_to(sim, _back(engine.clock.now), "return", "ТК1", 14_000)
    assert sim.offers["return"].state == "ready"
    _propose(sim, "return")
    assert sim.offers["return"].state == "declined"
    assert not sim.deals
    assert not any(truck.bindings for truck in engine.trucks.values())


def test_round_quote_cannot_use_a_competitors_booked_complement(engine):
    sim = _sim(engine)
    partner = _out(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=7_001)
    sim.add_cargo(partner)
    _offer_to(sim, _back(engine.clock.now), "return", "ТК1", 14_000)
    offer = sim.offers["return"]
    assert offer.state == "ready" and offer.round_cargo_id == partner.cargo_id
    truck = engine.trucks["ТК2-1"]
    truck.city = "msk"
    plan = plan_trip(engine, truck, partner)
    assert plan is not None
    assert sim._commit(plan, kind="own_fleet", customer="ТК2", rate=None, offer_id=None)
    _propose(sim, "return")
    assert offer.state == "declined"
    assert set(sim.deals) == {partner.cargo_id}
    assert sim.deals[partner.cargo_id].carrier_id == "ТК2"


def test_own_booking_releases_competing_forwarder_promises(engine):
    sim = _sim(engine)
    cargo = _out(engine.clock.now, shared=True, visibility=("ТК1", "Эксп1"), price_rub=20_000)
    _offer_to(sim, cargo, "waiting", "ТК2", 100_000)
    offer = sim.offers["waiting"]
    assert offer.state == "ready"
    assert sim.carrier._promised_trucks("ТК2")
    plan = plan_trip(engine, engine.trucks["ТК1-1"], cargo)
    assert plan is not None
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    sim._carriers()
    assert offer.state == "released"
    assert not sim.carrier._promised_trucks("ТК2")
    assert not sim.bus.conversations[offer.conversation_id].open


@pytest.mark.parametrize("old_speed", [1, 300])
def test_loading_retired_speed_preserves_scenario_defaults(scenario, tmp_path, old_speed):
    scenario = replace(
        scenario,
        cargo=replace(scenario.cargo, unclaimed_raise_pct=7),
    )
    raw = SystemSettings.from_scenario(scenario).to_dict()
    raw["cargo"].pop("unclaimed_raise_pct")
    raw["cargo"]["unclaimed_raise_max_carrier_pct"] = 23
    raw["cargo"]["unclaimed_raise_max_group_pct"] = 47
    raw["speed"]["default_local"] = old_speed
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps(raw))
    settings = load_system_settings(scenario, path)
    assert settings.default_local == scenario.speed.default_local
    assert settings.unclaimed_raise_pct == 7
    assert settings.solo_start_markup_pct == 15
    assert settings.solo_ceiling_markup_pct == 10
    assert "unclaimed_raise_max_carrier_pct" not in settings.to_dict()["cargo"]
    assert "unclaimed_raise_max_group_pct" not in settings.to_dict()["cargo"]


def test_combined_minimum_is_strict_even_when_the_partner_covers_the_threshold():
    rate = minimum_combined_rate(21_000, 10_000, 10_000)
    assert rate == 1
    assert combined_margin_clears(rate, 21_000, 10_000, 10_000)
    assert not combined_margin_clears(rate - 1, 21_000, 10_000, 10_000)


def test_own_round_is_available_even_when_its_truck_is_held_for_that_own_cargo(engine):
    engine.trucks = {"ТК1-1": engine.trucks["ТК1-1"]}
    sim = _sim(engine)
    own = _out(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=7_001)
    cargo = _back(engine.clock.now)
    sim.add_cargo(own)
    sim.add_cargo(cargo)
    assert sim.carrier._direct_rate_detail("ТК1", cargo) is None
    detail = sim.carrier._named_rate_detail("ТК1", cargo)
    assert detail is not None and detail["via_round"]
    assert detail["direct_rate"] is None and detail["partner_cargo_id"] == own.cargo_id
    _offer_to(sim, cargo, "back", "ТК1", detail["rate_rub"])
    assert sim.offers["back"].state == "ready"
    _propose(sim, "back")
    assert set(sim.deals) == {own.cargo_id, cargo.cargo_id}


def test_same_tick_probe_runs_confirmed_solos_before_a_shared_pair(engine):
    engine.trucks = {"ТК1-1": engine.trucks["ТК1-1"]}
    engine.scenario = replace(engine.scenario, speed_kmh=500, cargo=replace(engine.scenario.cargo, expire_days=1))
    document = default_document()
    _relink(document, "own", "next", "own_solos")
    _use(engine, "ТК1", document)
    sim = _sim(engine)
    remembered = _out(
        engine.clock.now - timedelta(days=1) + timedelta(hours=1), dest="vlg", dest_city_id=427, price_rub=40_000
    )
    _offer_to(sim, remembered, "old", "ТК1", 40_000)
    sim.carrier._answered[("ТК1", "old")] = (True, 40_000)
    shared = _cargo(
        engine.clock.now, cargo_id="C-SHARED", shared=True, owner_company_id=None, visibility=("ТК1",), price_rub=7_001
    )
    sim.add_cargo(shared)
    _offer_to(sim, _back(engine.clock.now), "new", "ТК1", 14_000)
    assert remembered.cargo_id in sim.deals
    assert shared.cargo_id not in sim.deals
    assert not sim.deals[remembered.cargo_id].pair_cargo_id


def test_same_tick_probe_books_an_earlier_own_trip_before_scanning_shared_cargo(engine):
    engine.trucks = {"ТК1-1": engine.trucks["ТК1-1"]}
    sim = _sim(engine)
    # Не покрывает подгон обратного груза до первого плеча и потому едет отдельно.
    earlier = _cargo(
        engine.clock.now,
        cargo_id="C-EARLY",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        origin="yar",
        origin_city_id=133,
        dest="msk",
        dest_city_id=3611,
        price_rub=8_000,
    )
    shared = _cargo(
        engine.clock.now, cargo_id="C-SHARED", shared=True, owner_company_id=None, visibility=("ТК1",), price_rub=7_001
    )
    sim.add_cargo(earlier)
    sim.add_cargo(shared)
    _offer_to(sim, _back(engine.clock.now), "new", "ТК1", 14_000)
    assert earlier.cargo_id in sim.deals
    assert shared.cargo_id not in sim.deals
