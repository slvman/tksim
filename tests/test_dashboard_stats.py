"""Блок stats снимка: ряды по дням, разбивка прибыли, исходы опросов, окно парка. И разметка вкладок под него."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.bus.local import Conversation
from tksim.ledger import daily_fixed_rub
from tksim.rates.provider import FixtureRateProvider
from tksim.scenario import Scenario
from tksim.sim.planner import TripPlan
from tksim.sim.runner import WorldSim
from tksim.sim.types import Deal, Offer
from tksim.web.app import create_app
from tksim.web.snapshot import build_snapshot
from tksim.web.stats import FLEET_AHEAD, FLEET_BACK, _truck_order, build_stats
from tksim.world.clock import MSK
from tksim.world.engine import WorldEngine
from tksim.world.movement import add_work

FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"
STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"


def _sim(engine: WorldEngine) -> WorldSim:
    return WorldSim(engine, FixtureRateProvider.from_path(FIXTURE), seed=7)


@pytest.fixture
def ran(engine: WorldEngine) -> WorldSim:
    sim = _sim(engine)
    sim.run_until(engine.clock.start + timedelta(days=3, hours=4))
    return sim


def test_series_add_up_to_run(ran: WorldSim) -> None:
    now = ran.engine.clock.now
    stats = build_snapshot(ran)["stats"]
    start = ran.engine.clock.start.astimezone(MSK).date()
    today = now.astimezone(MSK).date()
    assert stats["days"][0] == start.isoformat()
    assert stats["days"][-1] == today.isoformat()
    assert len(stats["days"]) == (today - start).days + 1
    cargos = list(ran.cargos.values())
    assert sum(stats["cargos"]["created"]) == len(cargos)
    assert sum(stats["cargos"]["delivered"]) == sum(1 for cargo in cargos if cargo.state == "delivered")
    assert sum(stats["cargos"]["expired"]) == sum(1 for cargo in cargos if cargo.state == "expired")
    assert all(len(series) == len(stats["days"]) for series in stats["cargos"].values())


def test_company_money_matches_ledger(ran: WorldSim) -> None:
    stats = build_stats(ran, ran.engine.clock.now)
    days = stats["days"]
    for row in stats["companies"]:
        company = next(item for item in ran.engine.scenario.companies if item.company_id == row["id"])
        assert row["cum_rub"][-1] == row["earned_rub"] == ran.earned_profit(row["id"])
        assert row["margin_rub"] == row["revenue_rub"] - row["cost_rub"]
        assert row["earned_rub"] == row["margin_rub"] - row["fixed_rub"]
        now = ran.engine.clock.now.astimezone(MSK)
        day_end = ran.engine.scenario.day_end
        closed = [
            day
            for day in days
            if now >= datetime.combine(date.fromisoformat(day), day_end, tzinfo=MSK)
        ]
        assert closed and closed[-1] != days[-1]
        expected_fixed = sum(
            daily_fixed_rub(company.fixed_cost_rub_per_month, int(day[:4]), int(day[5:7])) for day in closed
        )
        assert row["fixed_rub"] == expected_fixed
    # У всех компаний одинаковые постоянные — линия «только постоянные» сходится с их суммой.
    assert stats["fixed_ref_rub"] is not None
    assert stats["fixed_ref_rub"][-1] == -stats["companies"][0]["fixed_rub"]


def test_fixed_reference_absent_when_costs_differ(scenario: Scenario, tmp_path: Path) -> None:
    companies = tuple(
        replace(company, fixed_cost_rub_per_month=company.fixed_cost_rub_per_month + index * 1000)
        for index, company in enumerate(scenario.companies)
    )
    engine = WorldEngine(replace(scenario, companies=companies), seed=7, db_path=tmp_path / "fixed.sqlite")
    try:
        sim = _sim(engine)
        start = engine.clock.start.astimezone(MSK)
        engine.advance_to(datetime.combine(start.date(), engine.scenario.day_end, tzinfo=MSK))
        stats = build_stats(sim, engine.clock.now)
    finally:
        engine.close()
    assert stats["fixed_ref_rub"] is None


@pytest.mark.parametrize("before,after", [(600_000, 0), (600_000, 900_000), (0, 600_000)])
def test_fixed_reference_preserves_posted_days(engine: WorldEngine, before: int, after: int) -> None:
    engine.scenario = replace(
        engine.scenario,
        companies=tuple(replace(company, fixed_cost_rub_per_month=before) for company in engine.scenario.companies),
    )
    sim = _sim(engine)
    start = engine.clock.start.astimezone(MSK)
    assert build_stats(sim, engine.clock.now)["fixed_ref_rub"] == [0]
    close = datetime.combine(start.date(), engine.scenario.day_end, tzinfo=MSK)
    engine.advance_to(close)
    opening = -daily_fixed_rub(before, start.year, start.month)
    assert build_stats(sim, engine.clock.now)["fixed_ref_rub"] == [opening]

    engine.scenario = replace(
        engine.scenario,
        companies=tuple(replace(company, fixed_cost_rub_per_month=after) for company in engine.scenario.companies),
    )
    assert build_stats(sim, engine.clock.now)["fixed_ref_rub"] == [opening]
    engine.advance_to(start + timedelta(days=1))
    assert build_stats(sim, engine.clock.now)["fixed_ref_rub"] == [opening, opening]
    engine.advance_to(close + timedelta(days=1))
    today = engine.clock.now.astimezone(MSK)
    stats = build_stats(sim, engine.clock.now)
    expected = [opening, opening - daily_fixed_rub(after, today.year, today.month)]
    assert stats["fixed_ref_rub"] == expected
    # Без сделок линия совпадает с прибылью каждой компании, включая дни без проводок.
    assert all(row["cum_rub"] == expected for row in stats["companies"])


def test_fixed_reference_absent_when_histories_differ_despite_equal_totals(engine: WorldEngine) -> None:
    companies = engine.scenario.companies
    engine.scenario = replace(
        engine.scenario,
        companies=(replace(companies[0], fixed_cost_rub_per_month=300_000), *companies[1:]),
    )
    sim = _sim(engine)
    start = engine.clock.start.astimezone(MSK)
    engine.advance_to(datetime.combine(start.date(), engine.scenario.day_end, tzinfo=MSK))
    sim._accrue_fixed_costs()
    engine.scenario = replace(
        engine.scenario,
        companies=(replace(companies[0], fixed_cost_rub_per_month=900_000), *companies[1:]),
    )
    engine.advance_to(engine.clock.now + timedelta(days=1))
    sim.earned_profit(companies[0].company_id)
    engine.scenario = replace(engine.scenario, companies=companies)

    stats = build_stats(sim, engine.clock.now)
    assert {row["fixed_rub"] for row in stats["companies"]} == {40_000}
    assert stats["companies"][0]["cum_rub"] == [-10_000, -40_000]
    assert stats["companies"][1]["cum_rub"] == [-20_000, -40_000]
    assert stats["fixed_ref_rub"] is None


def test_offer_outcomes_count_every_offer(ran: WorldSim) -> None:
    stats = build_stats(ran, ran.engine.clock.now)
    for forwarder, outcomes in stats["offers"].items():
        assert sum(outcomes.values()) == sum(1 for offer in ran.offers.values() if offer.forwarder_id == forwarder)


def test_offer_outcomes_bucket_reasons(engine: WorldEngine) -> None:
    sim = _sim(engine)
    rows = [
        ("O-1", "declined", "late"),
        ("O-2", "declined", "late"),
        ("O-3", "declined", "low_rate"),
        ("O-4", "declined", None),
        ("O-5", "confirmed", None),
        ("O-6", "released", None),
        ("O-7", "sent", None),
        ("O-8", "agreed", None),
    ]
    for offer_id, state, reason in rows:
        sim.offers[offer_id] = Offer(
            offer_id=offer_id,
            cargo_id="C-1",
            forwarder_id="Эксп1",
            carrier_id="ТК1",
            round=1,
            rate_rub=10_000.0,
            state=state,
            reason=reason,
        )
    stats = build_stats(sim, engine.clock.now)
    assert stats["offers"] == {
        "Эксп1": {"late": 2, "low_rate": 1, "declined": 1, "confirmed": 1, "released": 1, "open": 2}
    }


def _dialog(sim: WorldSim, forwarder: str, carrier: str, cargo: str, messages: int, *, close: bool) -> str:
    sim.bus.can_open = lambda: True
    conversation = sim.bus.start(forwarder_id=forwarder, carrier_id=carrier, cargo_id=cargo, title=cargo)
    assert conversation is not None
    for index in range(messages):
        sim.bus.send(
            conversation_id=conversation.conversation_id,
            sender=forwarder if index % 2 == 0 else carrier,
            recipient=carrier if index % 2 == 0 else forwarder,
            text=f"m{index}",
            envelope={"type": "ask_price" if index == 0 else "quote", "run": "t"},
        )
    if close:
        sim.bus.close(conversation.conversation_id)
    return conversation.conversation_id


def _offer(
    sim: WorldSim,
    offer_id: str,
    conversation_id: str,
    *,
    cargo: str,
    forwarder: str,
    carrier: str,
    state: str,
    reason: str | None,
) -> None:
    sim.offers[offer_id] = Offer(
        offer_id=offer_id,
        cargo_id=cargo,
        forwarder_id=forwarder,
        carrier_id=carrier,
        round=1,
        rate_rub=1000.0,
        state=state,
        reason=reason,
        conversation_id=conversation_id,
    )


def test_dialog_stats_match_stored_dialogs(ran: WorldSim) -> None:
    """Итоги считают диалоги, сделки пары, отказы и реплики по уже лежащим данным."""
    dialogs = build_stats(ran, ran.engine.clock.now)["dialogs"]
    conversations = list(ran.bus.conversations.values())
    assert dialogs["total"] == len(conversations) > 0
    assert dialogs["open"] == sum(item.open for item in conversations)
    assert dialogs["closed"] == dialogs["total"] - dialogs["open"]

    def dealt(conversation: Conversation) -> bool:
        deal = ran.deals.get(conversation.cargo_id)
        return bool(
            deal is not None
            and deal.kind == "carriage"
            and conversation.carrier_id == deal.carrier_id
            and conversation.forwarder_id == deal.customer_id
        )

    assert dialogs["with_deal"] == sum(dealt(item) for item in conversations)
    assert dialogs["closed_without_deal"] == sum(not item.open and not dealt(item) for item in conversations)
    messages = sum(len(ran.bus.messages_in(item.conversation_id)) for item in conversations)
    assert dialogs["messages"] == messages > 0
    assert dialogs["avg_replies"] == pytest.approx(messages / dialogs["total"])
    assert set(dialogs["refusals"]) == {"low_rate", "late", "no_truck"}
    assert sum(dialogs["refusals"].values()) <= dialogs["closed_without_deal"]


def test_dialog_stats_bucket_deals_and_refusals(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    low = _dialog(sim, "Эксп1", "ТК1", "C-low", 3, close=True)
    low2 = _dialog(sim, "Эксп1", "ТК2", "C-low2", 1, close=True)
    late = _dialog(sim, "Эксп2", "ТК1", "C-late", 2, close=True)
    truck = _dialog(sim, "Эксп2", "ТК2", "C-truck", 4, close=True)
    ended = _dialog(sim, "Эксп1", "ТК3", "C-end", 2, close=True)
    _dialog(sim, "Эксп2", "ТК3", "C-silent", 2, close=True)
    dealt = _dialog(sim, "Эксп1", "ТК1", "C-deal", 5, close=True)
    rival = _dialog(sim, "Эксп1", "ТК2", "C-deal", 2, close=True)
    own = _dialog(sim, "Эксп2", "ТК1", "C-own", 2, close=True)
    live = _dialog(sim, "Эксп1", "ТК3", "C-open", 1, close=False)
    live_deal = _dialog(sim, "Эксп2", "ТК2", "C-live-deal", 2, close=False)
    mixed = _dialog(sim, "Эксп1", "ТК1", "C-mixed", 2, close=True)
    busy = _dialog(sim, "Эксп2", "ТК3", "C-busy", 1, close=True)
    _offer(sim, "O-low", low, cargo="C-low", forwarder="Эксп1", carrier="ТК1", state="declined", reason="low_rate")
    _offer(sim, "O-low2", low2, cargo="C-low2", forwarder="Эксп1", carrier="ТК2", state="declined", reason="low_rate")
    _offer(sim, "O-late", late, cargo="C-late", forwarder="Эксп2", carrier="ТК1", state="declined", reason="late")
    _offer(
        sim, "O-truck", truck, cargo="C-truck", forwarder="Эксп2", carrier="ТК2", state="declined", reason="no_truck"
    )
    _offer(sim, "O-end", ended, cargo="C-end", forwarder="Эксп1", carrier="ТК3", state="released", reason="day_end")
    _offer(sim, "O-deal", dealt, cargo="C-deal", forwarder="Эксп1", carrier="ТК1", state="confirmed", reason=None)
    _offer(sim, "O-rival", rival, cargo="C-deal", forwarder="Эксп1", carrier="ТК2", state="declined", reason="late")
    _offer(sim, "O-own", own, cargo="C-own", forwarder="Эксп2", carrier="ТК1", state="released", reason=None)
    _offer(sim, "O-live", live, cargo="C-open", forwarder="Эксп1", carrier="ТК3", state="sent", reason=None)
    _offer(
        sim,
        "O-live-deal",
        live_deal,
        cargo="C-live-deal",
        forwarder="Эксп2",
        carrier="ТК2",
        state="agreed",
        reason=None,
    )
    _offer(
        sim, "O-mixed-a", mixed, cargo="C-mixed", forwarder="Эксп1", carrier="ТК1", state="declined", reason="low_rate"
    )
    _offer(
        sim, "O-mixed-b", mixed, cargo="C-mixed", forwarder="Эксп1", carrier="ТК1", state="declined", reason="no_truck"
    )
    _offer(sim, "O-busy", busy, cargo="C-busy", forwarder="Эксп2", carrier="ТК3", state="declined", reason="truck_busy")

    def deal(cargo: str, kind: str, customer: str, carrier: str) -> None:
        sim.deals[cargo] = Deal(
            deal_id=f"D-{cargo}",
            cargo_id=cargo,
            kind=kind,
            customer_id=customer,
            carrier_id=carrier,
            truck_id="ТК1-1",
            offer_id=None,
            customer_price_rub=10_000,
            carrier_rate_rub=8_000,
            vat_basis="none",
            created_at=now,
        )

    deal("C-deal", "carriage", "Эксп1", "ТК1")
    deal("C-own", "own_fleet", "Эксп2", "ТК1")
    deal("C-live-deal", "carriage", "Эксп2", "ТК2")
    dialogs = build_stats(sim, now)["dialogs"]
    assert dialogs["total"] == 13
    assert dialogs["open"] == 2
    assert dialogs["closed"] == 11
    assert dialogs["with_deal"] == 2
    assert dialogs["closed_without_deal"] == 10
    assert dialogs["refusals"] == {"low_rate": 2, "late": 2, "no_truck": 1}
    assert dialogs["messages"] == 29
    assert dialogs["avg_replies"] == pytest.approx(29 / 13)


def test_dialog_stats_empty_without_dialogs(engine: WorldEngine) -> None:
    dialogs = build_stats(_sim(engine), engine.clock.now)["dialogs"]
    assert dialogs == {
        "total": 0,
        "open": 0,
        "closed": 0,
        "with_deal": 0,
        "closed_without_deal": 0,
        "refusals": {"low_rate": 0, "late": 0, "no_truck": 0},
        "messages": 0,
        "avg_replies": None,
    }


def test_ladder_counts_live_cargos_only(ran: WorldSim) -> None:
    stats = build_stats(ran, ran.engine.clock.now)
    live = [
        cargo
        for cargo in ran.cargos.values()
        if cargo.state in {"new", "searching"} and cargo.ladder is not None and cargo.price_rub is not None
    ]
    assert stats["ladder"]["live"] == len(live)
    assert 0 <= stats["ladder"]["at_ceiling"] <= len(live)


def test_fleet_window_and_utilization(ran: WorldSim) -> None:
    now = ran.engine.clock.now
    fleet = build_stats(ran, now)["fleet"]
    assert len(fleet["trucks"]) == len(ran.engine.trucks)
    order = [(row["company_id"], _truck_order(row["id"])) for row in fleet["trucks"]]
    assert order == sorted(order)
    seen = set()
    for truck in fleet["trucks"]:
        assert 0.0 <= truck["utilization_pct"] <= 100.0
        assert 0.0 <= truck["loaded_share_pct"] <= 100.0
        for trip in truck["trips"]:
            plan = ran.plans[trip["cargo_id"]]
            assert plan.truck_id == truck["id"]
            assert plan.unload_end >= now - FLEET_BACK and plan.depart_at <= now + FLEET_AHEAD
            assert (
                trip["arrive_pickup"]
                <= trip["load_start"]
                <= trip["load_end"]
                <= trip["arrive_dest"]
                <= trip["unload_end"]
            )
            assert trip["depart_at"] <= trip["load_start"]
            if trip["from_city"] != trip["origin"]:
                assert trip["depart_at"] <= trip["arrive_pickup"]
            seen.add(trip["cargo_id"])
    # Каждый действующий рейс в окне попадает на диаграмму.
    for cargo_id, plan in ran.plans.items():
        cargo = ran.cargos.get(cargo_id)
        if cargo is None or cargo.state == "expired":
            continue
        if plan.depart_at <= now < plan.unload_end:
            assert cargo_id in seen
    assert any(truck["utilization_pct"] > 0 for truck in fleet["trucks"])


def test_fleet_loaded_time_and_mileage_share(engine: WorldEngine) -> None:
    """Загрузка включает время погрузки и выгрузки. Простой и порожний её не поднимают.

    Рядом «с грузом» = гружёные / (гружёные + порожние). Простой в эту долю не входит.
    Нулевой пробег — 0%, без деления на ноль.
    """
    sim = _sim(engine)
    scenario = engine.scenario
    start = engine.clock.start
    day = scenario.day_seconds
    half = day // 2
    quarter = day // 4
    mid = add_work(start, half, day_start=scenario.day_start, day_end=scenario.day_end)
    end = add_work(start, day, day_start=scenario.day_start, day_end=scenario.day_end)
    later = add_work(end, half, day_start=scenario.day_start, day_end=scenario.day_end)
    ids = sorted(engine.trucks)

    def plan(truck_id: str, cargo_id: str, **overrides: object) -> None:
        fields: dict[str, object] = dict(
            cargo_id=cargo_id,
            truck_id=truck_id,
            origin_city="msk",
            dest_city="kzn",
            deadhead_km=0,
            loaded_km=0,
            depart_at=start,
            arrive_pickup=start,
            load_start=start,
            load_end=start,
            arrive_dest=start,
            unload_end=start,
        )
        fields.update(overrides)
        sim.plans[cargo_id] = TripPlan(**fields)  # type: ignore[arg-type]

    # Половина дня с грузом, потом простой. Порожнего нет.
    plan(ids[0], "C-HALF", loaded_km=400, arrive_dest=mid, unload_end=mid)
    # Весь день с грузом.
    plan(ids[1], "C-FULL", loaded_km=700, arrive_dest=end, unload_end=end)
    # Весь день порожний, груза нет. Раньше бронь подняла бы загрузку до 100%.
    plan(
        ids[2],
        "C-EMPTY",
        deadhead_km=200,
        arrive_pickup=end,
        load_start=end,
        load_end=end,
        arrive_dest=end,
        unload_end=end,
    )
    # Сначала порожний, потом столько же времени с грузом, сколько у C-HALF.
    plan(
        ids[3],
        "C-MIX",
        deadhead_km=100,
        loaded_km=300,
        arrive_pickup=mid,
        load_start=mid,
        load_end=mid,
        arrive_dest=end,
        unload_end=end,
    )
    # Простой до середины дня (ожидание погрузки), затем путь с грузом. Порожнего нет.
    plan(
        ids[4],
        "C-WAIT",
        loaded_km=250,
        load_start=mid,
        load_end=mid,
        arrive_dest=end,
        unload_end=end,
    )
    # Рейс ещё не начался: километры в плане есть, машина не ехала.
    plan(
        ids[5],
        "C-FUTURE",
        deadhead_km=80,
        loaded_km=500,
        depart_at=end,
        arrive_pickup=later,
        load_start=later,
        load_end=later,
        arrive_dest=add_work(later, half, day_start=scenario.day_start, day_end=scenario.day_end),
        unload_end=add_work(later, half, day_start=scenario.day_start, day_end=scenario.day_end),
    )
    idle = ids[6]
    # Погрузка и выгрузка занимают по четверти дня: загрузка включает их, пробег — нет.
    plan(
        ids[7],
        "C-HANDLING",
        loaded_km=300,
        load_end=add_work(start, quarter, day_start=scenario.day_start, day_end=scenario.day_end),
        arrive_dest=add_work(start, half + quarter, day_start=scenario.day_start, day_end=scenario.day_end),
        unload_end=end,
    )

    def column(moment: object) -> dict[str, dict[str, float]]:
        rows = build_stats(sim, moment)["fleet"]["trucks"]  # type: ignore[arg-type]
        return {row["id"]: row for row in rows}

    parked = column(start)
    for truck_id in ids:
        assert parked[truck_id]["utilization_pct"] == 0.0
        assert parked[truck_id]["loaded_share_pct"] == 0.0

    done = column(end)
    assert done[ids[0]]["utilization_pct"] == pytest.approx(50.0)
    assert done[ids[1]]["utilization_pct"] == pytest.approx(100.0)
    assert done[ids[1]]["utilization_pct"] > done[ids[0]]["utilization_pct"] > done[idle]["utilization_pct"]
    # Порожний и простой не поднимают загрузку выше такого же пробега с грузом.
    assert done[ids[2]]["utilization_pct"] == 0.0
    assert done[ids[3]]["utilization_pct"] == pytest.approx(done[ids[0]]["utilization_pct"])
    assert done[ids[4]]["utilization_pct"] == pytest.approx(done[ids[0]]["utilization_pct"])
    assert done[ids[5]]["utilization_pct"] == 0.0
    assert done[idle]["utilization_pct"] == 0.0
    assert done[ids[7]]["utilization_pct"] == pytest.approx(100.0)

    def share(loaded: float, deadhead: float) -> float:
        driven = loaded + deadhead
        return 0.0 if driven == 0 else 100.0 * loaded / driven

    assert done[ids[0]]["loaded_share_pct"] == pytest.approx(share(400, 0))
    assert done[ids[1]]["loaded_share_pct"] == pytest.approx(share(700, 0))
    assert done[ids[2]]["loaded_share_pct"] == pytest.approx(share(0, 200))
    assert done[ids[3]]["loaded_share_pct"] == pytest.approx(share(300, 100))
    # Простой до погрузки в долю не входит: знаменатель — только километры.
    assert done[ids[4]]["loaded_share_pct"] == pytest.approx(share(250, 0))
    assert done[ids[5]]["loaded_share_pct"] == 0.0
    assert done[idle]["loaded_share_pct"] == 0.0
    assert done[ids[7]]["loaded_share_pct"] == pytest.approx(100.0)

    loading = column(add_work(start, quarter, day_start=scenario.day_start, day_end=scenario.day_end))
    assert loading[ids[7]]["utilization_pct"] == pytest.approx(100.0)
    assert loading[ids[7]]["loaded_share_pct"] == 0.0

    # Середина гружёного плеча: в долю попадает только уже пройденное, не весь план.
    moment = add_work(start, half + quarter, day_start=scenario.day_start, day_end=scenario.day_end)
    partial = column(moment)
    assert partial[ids[3]]["loaded_share_pct"] == pytest.approx(share(150, 100))
    assert partial[ids[3]]["utilization_pct"] == pytest.approx(100.0 * quarter / (half + quarter))
    # Тот же гружёный кусок после простоя, не после порожнего: загрузка та же, доля — нет.
    assert partial[ids[4]]["utilization_pct"] == pytest.approx(partial[ids[3]]["utilization_pct"])
    assert partial[ids[4]]["loaded_share_pct"] == pytest.approx(share(125, 0))
    assert partial[ids[2]]["utilization_pct"] == 0.0
    assert partial[ids[2]]["loaded_share_pct"] == 0.0
    # Дальше по часам машина C-HALF уже стоит: простой снижает загрузку, долю пробега не трогает.
    assert done[ids[0]]["utilization_pct"] < partial[ids[0]]["utilization_pct"]
    assert partial[ids[0]]["loaded_share_pct"] == pytest.approx(done[ids[0]]["loaded_share_pct"])
    assert partial[idle]["loaded_share_pct"] == 0.0
    assert partial[ids[5]]["loaded_share_pct"] == 0.0


def test_truck_order_is_numeric() -> None:
    assert _truck_order("ТК1-9") < _truck_order("ТК1-10")
    assert _truck_order("Т") == ("Т", 0)


def test_dashboard_markup_has_tabs_and_chart_slots(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "stats.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        page = client.get("/").text
        state = client.get("/api/state").json()
        stats_js = client.get("/static/stats.js")
    assert ">Сейчас<" in page and ">Итоги<" in page
    assert 'id="tab-report"' in page and 'id="view-report"' in page
    assert 'id="kpis"' in page and 'id="panel-fleet"' in page and 'id="fleet"' in page
    assert 'id="chart-tip"' in page
    assert page.index("/static/stats.js") < page.index("/static/app.js")
    for slot in (
        "rep-line",
        "rep-coverage",
        "rep-margin-split",
        "rep-direct-profit",
        "rep-dirs",
        "rep-offers",
        "rep-dialogs",
        "rep-pairs",
        "rep-days",
    ):
        assert f'id="{slot}"' in page
    assert ">Распределение маржи<" in page and ">Прибыль ТК на прямом грузе<" in page
    assert "10 самых частых" not in page
    assert "Все направления прогона" in page
    assert "черта — её мин и макс" in page
    assert "точка — средняя ставка завершившихся рейсов" in page
    assert "средняя завершившихся рейсов" in stats_js.text
    assert "function atiAverageText(" in stats_js.text
    assert "function directionsViewPx(" in stats_js.text
    assert "ati_min_rub" in stats_js.text and "ati_max_rub" in stats_js.text
    assert "rows.slice(0, 10)" not in stats_js.text
    assert 'dirsNode.style.maxHeight = `${directionsViewPx()}px`' in stats_js.text
    css = client.get("/static/app.css").text
    assert "#rep-dirs" in css and "overflow-y: auto" in css
    assert "процент к ставке заказчика" in page
    assert "Доли по сумме рублей за прогон" in page
    assert "Не маржа к цене и не маржа к себестоимости." in page
    assert ">Диалоги<" in page
    for label in (
        "всего",
        "открыты",
        "закрыты без сделки",
        "со сделкой",
        "низкая ставка",
        "не успеть к погрузке",
        "нет машины",
        "реплик на диалог",
    ):
        assert label in stats_js.text
    assert "function dialogsHtml(" in stats_js.text
    assert "function marginSplitHtml(" in stats_js.text
    assert "function directProfitHtml(" in stats_js.text
    assert "Нет грузов через экспедитора" in stats_js.text
    assert "Нет прямых грузов без экспедитора" in stats_js.text
    assert "к ставке" in stats_js.text
    assert "нет ставки" in stats_js.text
    assert "Доли не посчитать: сумма прибылей нулевая или отрицательная." in stats_js.text
    assert "доля прибыли" in stats_js.text
    assert "доли по сумме рублей, не среднее по рейсам" in stats_js.text
    assert "ТК в убытке" in stats_js.text
    assert "stats.dialogs" in stats_js.text
    assert "role_margin" in stats_js.text
    assert stats_js.status_code == 200
    assert stats_js.headers["cache-control"] == "no-cache"
    for name in ("renderStats", "renderCargoFunnel", "companyPlHtml", "fleetSvg", "renderReport"):
        assert f"function {name}(" in stats_js.text
    assert 'class="ax">загрузка</text>' in stats_js.text
    assert 'class="ax">с грузом</text>' in stats_js.text
    assert "loaded_share_pct" in stats_js.text
    stats = state["stats"]
    assert stats["days"] and all(len(row["cum_rub"]) == len(stats["days"]) for row in stats["companies"])
    assert stats["offers"] == {} and stats["ratings"] == []
    assert stats["dialogs"]["total"] == 0
    assert stats["dialogs"]["avg_replies"] is None
    assert stats["dialogs"]["refusals"] == {"low_rate": 0, "late": 0, "no_truck": 0}
    split = state["freight"]["trips"]["role_margin"]
    assert split["via"]["trips"] == 0 and split["via"]["split_n"] == 0
    assert split["via"]["forwarder_share_pct"] is None
    assert split["via"]["carrier_share_pct"] is None
    assert split["via"]["forwarder_profit_rub"] == 0 and split["via"]["carrier_profit_rub"] == 0
    assert split["via"]["carrier_loss_trips"] == 0
    assert split["direct"]["trips"] == 0
    assert split["direct"]["avg_profit_rub"] is None
    assert split["direct"]["rate_n"] == 0
    assert split["direct"]["avg_profit_pct"] is None


FORMAT_RUN = r"""
const src = require("fs").readFileSync(process.argv[2], "utf8");
const pick = (name) => src.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}\\n`))[0];
eval(["absNum", "rubText", "pctText", "signedPct", "kRub", "niceStep", "plural", "dayLabel"].map(pick).join("\n"));
console.log(JSON.stringify({
  loss: rubText(-144897),
  gain: rubText(12000, true),
  zero: rubText(0, true),
  pct: pctText(44.4),
  tiny: pctText(-0.2),
  signed: signedPct(27.4),
  axis: kRub(-150000),
  steps: [niceStep(60000), niceStep(7), niceStep(0)],
  days: [plural(1, "день", "дня", "дней"), plural(3, "день", "дня", "дней"), plural(12, "день", "дня", "дней"), plural(21, "день", "дня", "дней")],
  label: dayLabel("2026-11-02"),
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
def test_chart_number_format(tmp_path: Path) -> None:
    script = tmp_path / "format.js"
    script.write_text(FORMAT_RUN, encoding="utf-8")
    out = subprocess.run(["node", str(script), str(STATIC / "stats.js")], check=True, capture_output=True, text=True)
    payload = json.loads(out.stdout)
    nb = " "
    assert payload["loss"] == f"−144{nb}897{nb}₽"
    assert payload["gain"] == f"+12{nb}000{nb}₽"
    assert payload["zero"] == f"0{nb}₽"
    assert payload["pct"] == f"44{nb}%"
    assert payload["tiny"] == f"0{nb}%"
    assert payload["signed"] == f"+27{nb}%"
    assert payload["axis"] == f"−150{nb}тыс"
    assert payload["steps"] == [100000, 10, 1]
    assert payload["days"] == ["день", "дня", "дней", "день"]
    assert payload["label"] == "02.11"


DIRECTIONS_RUN = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const pick = (name) => src.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}\\n`))[0];
function cityName(code) { return code; }
const CH = { panel: "#111", muted: "#888", grid: "#222", slate: "#999", blue: "#06c", red: "#c33" };
eval(["esc", "absNum", "rubText", "pctText", "signedPct", "kRub", "f1", "niceStep", "directionFrame", "directionsViewPx", "atiAverageText", "directionsSvg"].map(pick).join("\n"));
const rows = Array.from({ length: 11 }, (_, i) => ({
  origin: `o${i}`,
  dest: `d${i}`,
  count: 11 - i,
  share_pct: 1,
  weight_pct: 1,
  avg_rub: 50000,
  samples: 2,
  ati_avg_rub: 60000,
  ati_min_rub: 40000,
  ati_max_rub: 80000,
}));
rows[0].ati_min_rub = 10000;
rows[0].ati_max_rub = 500000;
rows[1].ati_min_rub = null;
rows[1].ati_max_rub = null;
rows[2].ati_avg_rub = null;
rows[2].ati_min_rub = null;
rows[2].ati_max_rub = null;
rows[3].ati_min_rub = null;
const svg = directionsSvg(640, rows);
const band = svg.match(/<g class="ati-band"><line x1="([\d.]+)" x2="([\d.]+)"/);
console.log(JSON.stringify({
  height: Number(svg.match(/height="(\d+)"/)[1]),
  view: directionsViewPx(),
  names: rows.every((row) => svg.includes(`${row.origin} → ${row.dest}`)),
  bands: (svg.match(/class="ati-band"/g) || []).length,
  x2: band ? Number(band[2]) : null,
  texts: rows.slice(0, 4).map(atiAverageText),
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
def test_direction_chart_shows_every_lane_and_ati_bounds(tmp_path: Path) -> None:
    """Все направления, не десятка. Мин и макс — рядом со средней, шкала их вмещает."""
    script = tmp_path / "directions.js"
    script.write_text(DIRECTIONS_RUN, encoding="utf-8")
    out = subprocess.run(["node", str(script), str(STATIC / "stats.js")], check=True, capture_output=True, text=True)
    payload = json.loads(out.stdout)
    nb = " "
    assert payload["view"] == 288
    assert payload["height"] == 314
    assert payload["names"] is True
    assert payload["bands"] == 8
    assert payload["x2"] is not None and payload["x2"] <= 544
    assert payload["texts"][0] == f"средняя ATI 60{nb}000{nb}₽ (10{nb}000–500{nb}000)"
    assert payload["texts"][1] == f"средняя ATI 60{nb}000{nb}₽"
    assert payload["texts"][2] == "средняя ATI нет данных ATI"
    assert payload["texts"][3] == f"средняя ATI 60{nb}000{nb}₽"
    assert "(" not in payload["texts"][1]
    assert "(" not in payload["texts"][3]


DIALOGS_RUN = r"""
const src = require("fs").readFileSync(process.argv[2], "utf8");
const pick = (name) => src.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}\\n`))[0];
const CH = { text: "#e7eef4" };
eval(["esc", "absNum", "avgRepliesText", "dialogsHtml"].map(pick).join("\n"));
const filled = dialogsHtml({
  total: 13, open: 2, closed: 11, with_deal: 2, closed_without_deal: 10,
  refusals: { low_rate: 2, late: 1, no_truck: 4 },
  messages: 29, avg_replies: 29 / 13,
});
const empty = dialogsHtml({
  total: 0, open: 0, closed: 0, with_deal: 0, closed_without_deal: 0,
  refusals: { low_rate: 0, late: 0, no_truck: 0 },
  messages: 0, avg_replies: null,
});
console.log(JSON.stringify({ filled, empty, avg: avgRepliesText(2.5), missing: avgRepliesText(null) }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
def test_dialog_totals_markup(tmp_path: Path) -> None:
    """Вкладка «Итоги» показывает счётчики диалогов теми же ячейками, что и остальные итоги."""
    script = tmp_path / "dialogs.js"
    script.write_text(DIALOGS_RUN, encoding="utf-8")
    out = subprocess.run(["node", str(script), str(STATIC / "stats.js")], check=True, capture_output=True, text=True)
    payload = json.loads(out.stdout)
    html = payload["filled"]["html"]
    note = payload["filled"]["note"]
    for label in (
        "всего",
        "открыты",
        "закрыты",
        "со сделкой",
        "закрыты без сделки",
        "низкая ставка",
        "не успеть к погрузке",
        "нет машины",
        "реплик на диалог",
    ):
        assert label in html
    assert ">13<" in html and ">2<" in html and ">11<" in html and ">10<" in html
    assert ">4<" in html
    assert "2,2" in html
    assert "Открыты <b>2</b> из <b>13</b>" in note
    assert "Со сделкой <b>2</b>" in note
    assert "закрыты без сделки <b>10</b>" in note
    assert "низкая ставка <b>2</b>" in note
    assert "не успеть к погрузке <b>1</b>" in note
    assert "нет машины <b>4</b>" in note
    assert "В среднем <b>2,2</b> реплик на диалог." in note
    assert payload["empty"]["note"] == ""
    assert ">0<" in payload["empty"]["html"]
    assert ">—<" in payload["empty"]["html"] or ">—</b>" in payload["empty"]["html"]
    assert payload["avg"] == "2,5"
    assert payload["missing"] == "—"


def test_utilization_counts_loaded_time_against_deadhead_and_idle(ran: WorldSim) -> None:
    """Загрузка — время с грузом; подгон и простой — отдельные доли, вместе 100 %."""
    fleet = build_stats(ran, ran.engine.clock.now)["fleet"]
    for truck in fleet["trucks"]:
        total = truck["utilization_pct"] + truck["deadhead_time_pct"] + truck["idle_pct"]
        assert abs(total - 100.0) < 1e-6
        assert truck["deadhead_time_pct"] >= 0.0 and truck["idle_pct"] >= 0.0
    summary = ran.summary()
    assert abs(summary.utilization + summary.deadhead_time_share + summary.idle_share - 1.0) < 1e-9
    # Подгон был: загрузка меньше, чем доля времени под бронью (прежний счёт).
    assert summary.deadhead_time_share > 0.0
    loaded = deadhead = span = 0
    for truck in ran.engine.trucks.values():
        truck_loaded, truck_deadhead, truck_span = ran.truck_time(truck.truck_id)
        loaded, deadhead, span = loaded + truck_loaded, deadhead + truck_deadhead, span + truck_span
    assert summary.utilization == loaded / span
