"""Блок stats снимка: ряды по дням, разбивка прибыли, исходы опросов, окно парка. И разметка вкладок под него."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.ledger import daily_fixed_rub
from tksim.rates.provider import FixtureRateProvider
from tksim.scenario import Scenario
from tksim.sim.planner import TripPlan
from tksim.sim.runner import WorldSim
from tksim.sim.types import Offer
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
        expected_fixed = sum(
            daily_fixed_rub(company.fixed_cost_rub_per_month, int(day[:4]), int(day[5:7])) for day in days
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
        stats = build_stats(_sim(engine), engine.clock.now)
    finally:
        engine.close()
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
    for slot in ("rep-line", "rep-coverage", "rep-dirs", "rep-offers", "rep-pairs", "rep-days"):
        assert f'id="{slot}"' in page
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
