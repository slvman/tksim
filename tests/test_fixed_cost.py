"""Фиксированные расходы: дневная доля месячной суммы в конце дня, без рейсов."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient

from tksim.ledger import daily_fixed_rub
from tksim.scenario import ScenarioError, load_scenario
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.world.clock import MSK
from tksim.world.engine import WorldEngine

FIXED = 600_000
OPENING = daily_fixed_rub(FIXED, 2026, 11)
CLOSE = datetime.fromisoformat("2026-11-02T18:00:00+03:00")


def _last_closed(moment: datetime, day_end: time) -> date:
    moment = moment.astimezone(MSK)
    close = datetime.combine(moment.date(), day_end, tzinfo=MSK)
    if moment >= close:
        return moment.date()
    return moment.date() - timedelta(days=1)


def _charged(monthly: int, start: datetime, end: datetime, day_end: time) -> tuple[int, list[str]]:
    total = 0
    labels: list[str] = []
    day = start.astimezone(MSK).date()
    last = _last_closed(end, day_end)
    if last < day:
        return 0, labels
    while day <= last:
        total += daily_fixed_rub(monthly, day.year, day.month)
        labels.append(f"fixed:{day:%Y-%m-%d}")
        day += timedelta(days=1)
    return total, labels


def test_opening_day_is_one_share_not_the_whole_month(scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "fixed.sqlite", bus_mode="local")
    sim = WorldSim(engine, _provider(), seed=4)
    assert engine.clock.start.astimezone(MSK).date().day == 2
    assert OPENING == 20_000
    assert sim.cargos == {}
    assert sim.deals == {}
    assert sim.ledger == []
    assert sim.earned_profit("Эксп1") == 0
    engine.advance_to(CLOSE)
    sim._accrue_fixed_costs()
    for company in scenario.companies:
        rows = [entry for entry in sim.ledger if entry.company_id == company.company_id]
        assert len(rows) == 1
        assert rows[0].cost_kind == "fixed_day"
        assert rows[0].role == "fixed"
        assert rows[0].revenue_rub == 0
        assert rows[0].cost_rub == OPENING
        assert rows[0].profit_rub == -OPENING
        assert rows[0].sim_at == CLOSE
        assert rows[0].cargo_id == "fixed:2026-11-02"
        assert sim.earned_profit(company.company_id) == -OPENING
    stored = engine.store.ledger(engine.run_id)
    assert len(stored) == 6
    assert {row["company_id"] for row in stored} == {company.company_id for company in scenario.companies}
    assert not any(entry.cargo_id == "fixed:2026-11-01" for entry in sim.ledger)
    engine.close()


def test_each_closed_day_is_charged_and_the_open_day_is_not(scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "days.sqlite", bus_mode="local")
    sim = WorldSim(engine, _provider(), seed=4)
    day_end = scenario.day_end
    december_morning = datetime.fromisoformat("2026-12-01T08:00:00+03:00")
    engine.advance_to(december_morning)
    total, labels = _charged(FIXED, engine.clock.start, engine.clock.now, day_end)
    assert labels[-1] == "fixed:2026-11-30"
    assert sim.earned_profit("Эксп1") == -total
    assert [entry.cargo_id for entry in sim.ledger if entry.company_id == "ТК3"] == labels
    december_close = datetime.fromisoformat("2026-12-01T18:00:00+03:00")
    engine.advance_to(december_close)
    sim._accrue_fixed_costs()
    first_december = next(entry for entry in sim.ledger if entry.company_id == "ТК3" and entry.cargo_id == "fixed:2026-12-01")
    assert first_december.sim_at == december_close
    assert first_december.cost_rub == daily_fixed_rub(FIXED, 2026, 12)
    november = [entry for entry in sim.ledger if entry.company_id == "ТК3" and entry.cargo_id.startswith("fixed:2026-11")]
    assert len(november) == 29
    assert sum(entry.cost_rub for entry in november) == 29 * OPENING
    before = len(sim.ledger)
    sim._accrue_fixed_costs()
    later = datetime.fromisoformat("2026-12-20T12:00:00+03:00")
    engine.advance_to(later)
    sim._accrue_fixed_costs()
    _total, more = _charged(FIXED, december_close + timedelta(days=1), engine.clock.now, day_end)
    assert len(more) == 18
    assert more[0] == "fixed:2026-12-02" and more[-1] == "fixed:2026-12-19"
    assert len(sim.ledger) == before + 18 * 6
    february = datetime.fromisoformat("2027-02-01T00:00:00+03:00")
    engine.advance_to(february)
    full, months = _charged(FIXED, engine.clock.start, engine.clock.now, day_end)
    assert "fixed:2027-02-01" not in months
    assert sim.earned_profit("ТК1") == -full
    assert [entry.cargo_id for entry in sim.ledger if entry.company_id == "ТК1"] == months
    engine.close()


def test_zero_fixed_cost_writes_no_entry(scenario, tmp_path) -> None:
    companies = tuple(
        replace(company, fixed_cost_rub_per_month=0) if company.company_id == "Эксп2" else company
        for company in scenario.companies
    )
    tuned = replace(scenario, companies=companies)
    engine = WorldEngine(tuned, seed=4, db_path=tmp_path / "zero.sqlite", bus_mode="local")
    sim = WorldSim(engine, _provider(), seed=4)
    assert sim.earned_profit("Эксп2") == 0
    assert sim.earned_profit("ТК2") == 0
    engine.advance_to(CLOSE)
    assert sim.earned_profit("Эксп2") == 0
    assert not any(entry.company_id == "Эксп2" for entry in sim.ledger)
    assert sim.earned_profit("ТК2") == -OPENING
    engine.close()


def test_fixed_cost_must_be_a_non_negative_integer(tmp_path) -> None:
    source = load_scenario().path.read_text(encoding="utf-8")
    path = tmp_path / "scenario.toml"
    path.write_text(source.replace("fixed_cost_rub_per_month = 600000\n", "", 6), encoding="utf-8")
    loaded = load_scenario(path)
    assert all(company.fixed_cost_rub_per_month == 0 for company in loaded.companies)
    for bad in ("-1", "600000.5", "true"):
        broken = tmp_path / f"bad-{bad}.toml"
        broken.write_text(
            source.replace("fixed_cost_rub_per_month = 600000", f"fixed_cost_rub_per_month = {bad}", 1),
            encoding="utf-8",
        )
        with pytest.raises(ScenarioError, match=r"fixed_cost_rub_per_month"):
            load_scenario(broken)


def test_company_page_shows_the_daily_charge(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        page = client.get("/company/Эксп1")
        assert page.status_code == 200
        script = client.get("/static/company.js").text
        assert "фиксированные" in script
        assert "₽/мес" in script
        morning = client.get("/api/companies/Эксп1").json()
        assert morning["money"]["fixed_cost_rub_per_month"] == FIXED
        assert morning["money"]["history"] == []
        assert morning["company"]["earned_rub"] == 0
        client.app.state.session.engine.advance_to(CLOSE)
        detail = client.get("/api/companies/Эксп1").json()
        assert detail["money"]["history"][0]["title"] == "фиксированные расходы, 02.11.2026"
        assert detail["money"]["history"][0]["profit_rub"] == -OPENING
        assert detail["company"]["earned_rub"] == -OPENING


def _provider():
    from pathlib import Path

    from tksim.rates.provider import FixtureRateProvider

    return FixtureRateProvider.from_path(Path(__file__).parent / "fixtures" / "average_prices_demo.json")
