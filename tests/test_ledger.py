"""Формулы прибыли: свой парк, Эксп→ТК, сорванная сделка, округление."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from tksim.cargo.ladder import Ladder
from tksim.cargo.model import Cargo
from tksim.ledger import deal_profit_lines
from tksim.money import rubles
from tksim.rates.provider import FixtureRateProvider
from tksim.scenario import Scenario
from tksim.sim.runner import Deal, WorldSim
from tksim.world.engine import WorldEngine

FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"


def test_own_fleet_profit_is_price_minus_cost() -> None:
    lines = deal_profit_lines(
        kind="own_fleet",
        customer_id="ТК1",
        carrier_id="ТК1",
        customer_price_rub=12_000,
        carrier_rate_rub=12_000,
        run_cost_rub=10_000,
    )
    assert len(lines) == 1
    assert lines[0].company_id == "ТК1"
    assert lines[0].role == "carrier"
    assert lines[0].revenue_rub == 12_000
    assert lines[0].cost_rub == 10_000
    assert lines[0].profit_rub == 2_000
    assert lines[0].cost_kind == "run_cost"


def test_forwarder_to_carrier_splits_margin_and_run_cost() -> None:
    lines = deal_profit_lines(
        kind="carriage",
        customer_id="Эксп1",
        carrier_id="ТК3",
        customer_price_rub=11_500,
        carrier_rate_rub=9_800,
        run_cost_rub=9_000,
    )
    by_company = {line.company_id: line for line in lines}
    assert set(by_company) == {"Эксп1", "ТК3"}
    fwd = by_company["Эксп1"]
    assert fwd.role == "forwarder"
    assert fwd.revenue_rub == 11_500
    assert fwd.cost_rub == 9_800
    assert fwd.profit_rub == 1_700
    assert fwd.cost_kind == "carrier_rate"
    carrier = by_company["ТК3"]
    assert carrier.role == "carrier"
    assert carrier.revenue_rub == 9_800
    assert carrier.cost_rub == 9_000
    assert carrier.profit_rub == 800
    assert carrier.cost_kind == "run_cost"


def test_expired_cargo_gives_no_profit(scenario: Scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "ledger.sqlite", bus_mode="local")
    sim = WorldSim(engine, FixtureRateProvider.from_path(FIXTURE), seed=4)
    now = engine.clock.now
    cargo = Cargo(
        cargo_id="C-FAIL",
        owner_company_id="Эксп1",
        visibility=("Эксп1",),
        shared=False,
        channel="private",
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        weight_t=20.0,
        body_type="tent",
        created_at=now,
        price_rub=10_000.0,
        source="average_prices",
        vat_basis="without_vat",
        demo=True,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_000, ceiling_rub=14_000),
        state="expired",
        close_reason="expired",
    )
    sim.cargos[cargo.cargo_id] = cargo
    sim.deals[cargo.cargo_id] = Deal(
        deal_id="D-FAIL",
        cargo_id=cargo.cargo_id,
        kind="carriage",
        customer_id="Эксп1",
        carrier_id="ТК1",
        truck_id="ТК1-1",
        offer_id=None,
        customer_price_rub=10_000,
        carrier_rate_rub=8_500,
        vat_basis="without_vat",
        created_at=now,
    )
    assert sim.deal_money(cargo.cargo_id) == []
    assert sim.expected_profit("Эксп1") == 0
    assert sim.earned_profit("Эксп1") == 0
    assert sim.expected_profit("ТК1") == 0
    assert sim.earned_profit("ТК1") == 0
    engine.close()


def test_profit_rounds_half_up_to_whole_rubles() -> None:
    assert rubles(10_000.4) == 10_000
    assert rubles(10_000.5) == 10_001
    lines = deal_profit_lines(
        kind="own_fleet",
        customer_id="ТК2",
        carrier_id="ТК2",
        customer_price_rub=10_000.5,
        carrier_rate_rub=10_000.5,
        run_cost_rub=9_001,
    )
    assert lines[0].revenue_rub == 10_001
    assert lines[0].cost_rub == 9_001
    assert lines[0].profit_rub == 1_000


def test_delivery_recognizes_profit_and_stores_sqlite(scenario: Scenario, tmp_path) -> None:
    db = tmp_path / "ledger-run.sqlite"
    engine = WorldEngine(scenario, seed=4, db_path=db, bus_mode="local")
    sim = WorldSim(engine, FixtureRateProvider.from_path(FIXTURE), seed=4)
    now = engine.clock.now
    cargo = Cargo(
        cargo_id="C-OWN",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        shared=False,
        channel="private",
        origin="msk",
        dest="vrn",
        origin_city_id=3611,
        dest_city_id=40,
        weight_t=20.0,
        body_type="tent",
        created_at=now,
        price_rub=15_000.0,
        source="average_prices",
        vat_basis="without_vat",
        demo=True,
        ladder=Ladder(average_rub=12_000, step_pct=0, start_rub=12_000, ceiling_rub=16_800),
        state="assigned",
    )
    sim.cargos[cargo.cargo_id] = cargo
    sim.deals[cargo.cargo_id] = Deal(
        deal_id="D-OWN",
        cargo_id=cargo.cargo_id,
        kind="own_fleet",
        customer_id="ТК1",
        carrier_id="ТК1",
        truck_id="ТК1-1",
        offer_id=None,
        customer_price_rub=15_000,
        carrier_rate_rub=15_000,
        vat_basis="without_vat",
        created_at=now,
    )
    carrier = next(company for company in scenario.companies if company.company_id == "ТК1")
    cost = rubles(carrier.cost_rub_per_km * scenario.lane("msk", "vrn").km)
    engine.advance_to(datetime.fromisoformat("2026-11-02T18:00:00+03:00"))
    assert sim.expected_profit("ТК1") == 15_000 - cost
    assert sim.earned_profit("ТК1") == -20_000
    cargo.state = "delivered"
    sim._recognize_profit(cargo)
    sim._recognize_profit(cargo)  # идемпотентно
    assert sim.earned_profit("ТК1") == 15_000 - cost - 20_000
    assert sim.expected_profit("ТК1") == 0
    stored = engine.store.ledger(engine.run_id, company_id="ТК1")
    deal = next(row for row in stored if row["cost_kind"] == "run_cost")
    fixed = next(row for row in stored if row["cost_kind"] == "fixed_day")
    assert len(stored) == 2
    assert deal["profit_rub"] == 15_000 - cost
    assert deal["revenue_rub"] == 15_000
    assert deal["cost_rub"] == cost
    assert fixed["profit_rub"] == -20_000
    assert fixed["revenue_rub"] == 0
    assert fixed["cost_rub"] == 20_000
    engine.close()
