"""Регрессии ревью: атомарный круг, признанные деньги, граница дня, кэш и история парка."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from test_phase1_sim import _cargo
from test_round_trip_memory import _answer, _back, _envelopes, _offer_to, _out, _sim
from tksim.agents.daily import DailyParameterAgent, company_view, daily_history
from tksim.sim.planner import plan_trip
from tksim.sim.types import Booking
from tksim.web.snapshot import build_snapshot


def _change_company(engine, **fields):
    engine.scenario = replace(
        engine.scenario,
        companies=tuple(replace(c, **fields) if c.company_id == "ТК1" else c for c in engine.scenario.companies),
    )


def _book(sim, cargo, truck_id="ТК1-1"):
    sim.add_cargo(cargo)
    plan = plan_trip(sim.engine, sim.engine.trucks[truck_id], cargo)
    assert plan is not None
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    return plan


def test_shared_return_cannot_subsidize_unsecured_loss(engine):
    sim = _sim(engine)
    now = engine.clock.now
    for truck in engine.trucks.values():
        if truck.company_id == "ТК2":
            truck.city, truck.city_id = "kzn", 80
    sim.add_cargo(_out(now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=9000))
    sim.add_cargo(_back(now, shared=True, owner_company_id=None, visibility=("ТК1", "ТК2"), price_rub=14000))
    sim._own_and_shared()
    assert "C-OUT" not in sim.deals
    assert sim.deals["C-BACK"].carrier_id == "ТК2"
    assert all(not t.bindings for t in sim._company_trucks("ТК1"))


def test_outbound_below_cost_leaves_with_a_covering_return(engine):
    """Исходящее ниже себестоимости уезжает со своим обратным.

    Цена — лестница груза, не новая ₽/км. Обратное покрывает свою себестоимость,
    общая маржа пары строго выше 5 %.
    """
    sim = _sim(engine)
    now = engine.clock.now
    sim.add_cargo(_out(now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=9000))
    sim.add_cargo(_back(now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=14000))
    assert sim._own_and_shared()
    out, back = sim.deals["C-OUT"], sim.deals["C-BACK"]
    assert out.truck_id == back.truck_id
    assert out.pair_deal_id == back.deal_id and back.pair_deal_id == out.deal_id
    assert (out.customer_price_rub, back.customer_price_rub) == (9000, 14000)
    assert len(engine.trucks[out.truck_id].bindings) == 2


def test_return_below_cost_does_not_open_the_round(engine):
    """Обратное плечо ниже себестоимости пару не открывает. Плюсовый рейс едет сам."""
    sim = _sim(engine)
    now = engine.clock.now
    sim.add_cargo(_out(now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=14000))
    sim.add_cargo(_back(now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=9000))
    sim._own_and_shared()
    assert "C-BACK" not in sim.deals
    out = sim.deals["C-OUT"]
    assert out.pair_deal_id is None
    assert out.customer_price_rub == 14000
    assert len(engine.trucks[out.truck_id].bindings) == 1


def test_dependent_own_legs_are_reserved_on_one_truck(engine):
    sim = _sim(engine)
    now = engine.clock.now
    # Вторая свободная машина стоит у обратного груза: одиночная бронь разорвала бы пару.
    engine.trucks["ТК1-2"].city, engine.trucks["ТК1-2"].city_id = "kzn", 80
    sim.add_cargo(_out(now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=10800))
    sim.add_cargo(_back(now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=14000))
    assert sim._own_and_shared()
    out, back = sim.deals["C-OUT"], sim.deals["C-BACK"]
    assert out.truck_id == back.truck_id
    assert out.pair_deal_id == back.deal_id and back.pair_deal_id == out.deal_id
    assert len(engine.trucks[out.truck_id].bindings) == 2


def test_invalid_second_leg_leaves_no_partial_booking(engine):
    sim = _sim(engine)
    first_cargo, second_cargo = _out(engine.clock.now), _back(engine.clock.now)
    sim.add_cargo(first_cargo)
    sim.add_cargo(second_cargo)
    truck = engine.trucks["ТК1-1"]
    first = plan_trip(engine, truck, first_cargo)
    assert first is not None
    second = sim.carrier._second_plan(truck, first, second_cargo)
    assert second is not None
    second = replace(second, depart_at=first.depart_at)  # пересечение, обнаруженное только во втором плече
    assert (
        sim._try_commit_many(
            [
                Booking(first, "own_fleet", "ТК1", None, None, second.cargo_id),
                Booking(second, "own_fleet", "ТК1", None, None, first.cargo_id),
            ]
        )
        is not None
    )
    assert not sim.deals and not sim.plans and not truck.bindings
    assert engine.store.bindings(engine.run_id) == []
    assert engine.next_event_at() is None
    assert first_cargo.state == second_cargo.state == "new"


@pytest.mark.parametrize("start_city", ["msk", "yar"])
def test_delivered_cost_and_profit_survive_live_cost_change(engine, start_city):
    sim = _sim(engine)
    truck = engine.trucks["ТК1-1"]
    truck.city, truck.city_id = start_city, engine.scenario.city(start_city).city_id
    cargo = _cargo(engine.clock.now, owner_company_id="ТК1", price_rub=12000)
    plan = _book(sim, cargo)
    engine.advance_to(plan.unload_end)
    sim._refresh()
    before = sim.deal_money(cargo.cargo_id)
    empty_cost = sim._empty_cost("ТК1", plan.deadhead_km)
    assert before[0]["profit_rub"] == 2000 - empty_cost
    _change_company(engine, cost_rub_per_km=25)
    engine.scenario = replace(engine.scenario, empty_cost_rub_per_km=0.2)
    assert sim.deal_money(cargo.cargo_id) == before
    view = company_view(sim, engine.clock.now)
    assert view["deals"][0]["loaded_cost_rub"] == 10000
    assert view["deals"][0]["empty_cost_rub"] == empty_cost
    assert view["deals"][0]["margin_pct"] == round((2000 - empty_cost) / (10000 + empty_cost) * 100, 2)
    sim._recognize_profit(cargo)
    entries = [e for e in sim.ledger if e.cargo_id == cargo.cargo_id]
    assert len(entries) == 1 and entries[0].profit_rub == 2000 - empty_cost


def test_pending_cost_still_tracks_live_settings(engine):
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, owner_company_id="ТК1", price_rub=12000)
    _book(sim, cargo)
    _change_company(engine, cost_rub_per_km=25)
    km = engine.scenario.lane("msk", "kzn").km
    assert km == 830
    assert sim.deal_money(cargo.cargo_id)[0]["profit_rub"] == 12_000 - 25 * km


def test_delivery_at_close_is_in_that_days_model_input(engine):
    # msk→kzn 830 км ровно 10 ч = 18:00, стоянки выключены: иначе +4 ч уезжают на следующее утро.
    engine.scenario = replace(engine.scenario, speed_kmh=83, load_unload_hours=0)
    sim = _sim(engine)
    sim.generator._streams.clear()
    cargo = _cargo(engine.clock.now, owner_company_id="ТК1", price_rub=12000)
    plan = _book(sim, cargo)
    assert plan.unload_end == engine.clock.now.replace(hour=18)
    prompts = []

    class Capture:
        def complete(self, prompt):
            prompts.append(prompt)
            return "{}"

    sim.daily_agent = DailyParameterAgent(Capture())
    sim._process(plan.unload_end)
    payload = json.loads(prompts[0].split("Данные ТК1:\n")[1])
    assert payload["deals"][0]["recognized"] is True
    assert payload["money"]["day_revenue_rub"] == 12000
    assert payload["history"][-1]["profit_rub"] == 2000 - 20000
    entry = next(e for e in sim.ledger if e.cargo_id == cargo.cargo_id)
    assert entry.sim_at == plan.unload_end


def test_late_refresh_uses_delivery_time_not_observation_time(engine):
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, owner_company_id="ТК1", price_rub=12000)
    plan = _book(sim, cargo)
    engine.advance_to(plan.unload_end + timedelta(days=1))
    sim._refresh()
    assert next(e for e in sim.ledger if e.cargo_id == cargo.cargo_id).sim_at == plan.unload_end


@pytest.mark.parametrize("monthly", [0, 1])
def test_zero_or_rounded_zero_days_are_not_retroactively_charged(engine, monthly):
    _change_company(engine, fixed_cost_rub_per_month=monthly)
    sim = _sim(engine)
    engine.advance_to(engine.clock.now + timedelta(days=3))
    sim._accrue_fixed_costs()
    _change_company(engine, fixed_cost_rub_per_month=600000)
    sim._accrue_fixed_costs()
    assert sim.earned_profit("ТК1") == 0
    engine.advance_to(engine.clock.now + timedelta(days=1))
    assert sim.earned_profit("ТК1") == -20000


@pytest.mark.parametrize("change", ["cost", "threshold"])
def test_failed_memory_pair_is_reconsidered_after_company_change(engine, change):
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", 10400)
    sim.add_cargo(_out(now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=10400))
    sim._own_and_shared()
    assert not _envelopes(sim, "round_ask")
    if change == "cost":
        _change_company(engine, cost_rub_per_km=8000 / engine.scenario.lane("msk", "kzn").km)
    else:
        tuning = replace(sim._company("ТК1").tuning, round_trip_margin_pct=-20)
        _change_company(engine, tuning=tuning)
    sim._own_and_shared()
    assert _envelopes(sim, "round_ask")
    _answer(sim)
    assert set(sim.deals) == {"C-OUT", "C-BACK"}


def test_retiring_used_idle_truck_keeps_history_and_can_restore_it(engine):
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, owner_company_id="ТК1", price_rub=12000)
    plan = _book(sim, cargo, "ТК1-5")
    engine.advance_to(plan.unload_end)
    sim._refresh()
    before, _ = daily_history(sim, engine.clock.now)
    original = engine.scenario
    engine.scenario = replace(original, trucks=tuple(t for t in original.trucks if t.truck_id != "ТК1-5"))
    assert engine.sync_roster() == []
    assert "ТК1-5" not in engine.trucks
    assert engine.store.bindings(engine.run_id)[0].cargo_id == cargo.cargo_id
    after, _ = daily_history(sim, engine.clock.now)
    assert [d["loaded_km"] for d in after] == [d["loaded_km"] for d in before]
    row = next(r for r in build_snapshot(sim)["trips"] if r["cargo_id"] == cargo.cargo_id)
    assert row["company_id"] == "ТК1"
    engine.scenario = original
    assert engine.sync_roster() == []
    truck = engine.trucks["ТК1-5"]
    assert truck.city == "kzn" and truck.bindings[0].cargo_id == cargo.cargo_id
    assert "ТК1-5" not in engine.retired_trucks


def test_future_booking_prevents_retirement(engine):
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now)
    _book(sim, cargo, "ТК1-5")
    engine.scenario = replace(engine.scenario, trucks=tuple(t for t in engine.scenario.trucks if t.truck_id != "ТК1-5"))
    assert engine.sync_roster() == ["ТК1-5"]
    assert "ТК1-5" in engine.trucks


def test_memory_pair_reconsidered_when_fleet_location_changes(engine):
    sim = _sim(engine)
    for truck in sim._company_trucks("ТК1"):
        truck.city, truck.city_id = "rnd", engine.scenario.city("rnd").city_id
    _offer_to(sim, _back(engine.clock.now), "back", "ТК1", 11000)
    sim.add_cargo(_out(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",), price_rub=11000))
    sim._own_and_shared()
    assert not _envelopes(sim, "round_ask")
    truck = engine.trucks["ТК1-1"]
    truck.city, truck.city_id = "msk", 3611
    sim._own_and_shared()
    assert _envelopes(sim, "round_ask")
    _answer(sim)
    assert set(sim.deals) == {"C-OUT", "C-BACK"}
