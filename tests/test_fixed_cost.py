"""Фиксированные расходы компании: 600 000 ₽ за календарный месяц МСК, без рейсов."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from tksim.scenario import ScenarioError, load_scenario
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.world.engine import WorldEngine

FIXED = 600_000


def test_each_company_is_charged_for_the_opening_month_without_trips(scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "fixed.sqlite", bus_mode="local")
    sim = WorldSim(engine, _provider(), seed=4)
    assert sim.cargos == {}
    assert sim.deals == {}
    for company in scenario.companies:
        rows = [entry for entry in sim.ledger if entry.company_id == company.company_id]
        assert len(rows) == 1
        assert rows[0].cost_kind == "fixed_month"
        assert rows[0].role == "fixed"
        assert rows[0].revenue_rub == 0
        assert rows[0].cost_rub == FIXED
        assert rows[0].profit_rub == -FIXED
        assert rows[0].sim_at == engine.clock.start
        assert rows[0].cargo_id == "fixed:2026-11"
        assert sim.earned_profit(company.company_id) == -FIXED
    stored = engine.store.ledger(engine.run_id)
    assert len(stored) == 6
    assert {row["company_id"] for row in stored} == {company.company_id for company in scenario.companies}
    engine.close()


def test_later_calendar_months_are_charged_when_the_clock_enters_them(scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "months.sqlite", bus_mode="local")
    sim = WorldSim(engine, _provider(), seed=4)
    engine.advance_to(datetime.fromisoformat("2026-12-01T00:00:00+03:00"))
    assert sim.earned_profit("Эксп1") == -2 * FIXED
    labels = [entry.cargo_id for entry in sim.ledger if entry.company_id == "ТК3"]
    assert labels == ["fixed:2026-11", "fixed:2026-12"]
    december = next(entry for entry in sim.ledger if entry.company_id == "ТК3" and entry.cargo_id == "fixed:2026-12")
    assert december.sim_at == datetime.fromisoformat("2026-12-01T00:00:00+03:00")
    before = len(sim.ledger)
    sim._accrue_fixed_costs()
    engine.advance_to(datetime.fromisoformat("2026-12-20T12:00:00+03:00"))
    sim._accrue_fixed_costs()
    assert len(sim.ledger) == before
    engine.advance_to(datetime.fromisoformat("2027-02-01T00:00:00+03:00"))
    assert sim.earned_profit("ТК1") == -4 * FIXED
    months = [entry.cargo_id for entry in sim.ledger if entry.company_id == "ТК1"]
    assert months == ["fixed:2026-11", "fixed:2026-12", "fixed:2027-01", "fixed:2027-02"]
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
    assert not any(entry.company_id == "Эксп2" for entry in sim.ledger)
    assert sim.earned_profit("ТК2") == -FIXED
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


def test_company_page_shows_fixed_cost_in_the_money_block(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        page = client.get("/company/Эксп1")
        assert page.status_code == 200
        script = client.get("/static/company.js").text
        assert "фиксированные" in script
        assert "₽/мес" in script
        detail = client.get("/api/companies/Эксп1").json()
        assert detail["money"]["fixed_cost_rub_per_month"] == FIXED
        assert detail["money"]["history"][0]["title"] == "фиксированные расходы, ноябрь 2026"
        assert detail["company"]["earned_rub"] == -FIXED


def _provider():
    from pathlib import Path

    from tksim.rates.provider import FixtureRateProvider

    return FixtureRateProvider.from_path(Path(__file__).parent / "fixtures" / "average_prices_demo.json")
