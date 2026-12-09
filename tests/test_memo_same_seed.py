"""Память плана, ценности города и маржи пары не меняет решения и прибыль при том же зерне."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from test_phase1_sim import _cargo
from tksim.agents.rules import PositionTable
from tksim.rates.snapshot import open_default_provider
from tksim.scenario import load_scenario
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.world.engine import Binding, WorldEngine

DAYS = 2


def test_position_table_skips_rate_factor_while_the_inputs_hold(engine: WorldEngine) -> None:
    sim = WorldSim(engine, open_default_provider(), seed=engine.seed)
    first = sim._position_table("ТК1")
    assert first[1], "у ТК1 есть оценки городов"
    calls = {"company": 0, "factor": 0}
    company = sim._company
    factor = sim._rate_factor

    def count_company(carrier_id: str):
        calls["company"] += 1
        return company(carrier_id)

    def count_factor(carrier_id: str) -> float:
        calls["factor"] += 1
        return factor(carrier_id)

    sim._company = count_company  # type: ignore[method-assign]
    sim._rate_factor = count_factor  # type: ignore[method-assign]
    assert sim._position_table("ТК1") == first
    assert calls == {"company": 0, "factor": 0}
    # Доля ставки — наблюдённые сделки. Пока их кортеж тот же, короткий путь его не пересчитывает.
    sim._rate_seen["ТК1"] = (1, 1.25)
    shifted = sim._position_table("ТК1")
    assert calls["factor"] >= 1 and calls["company"] >= 1
    # В условной схеме флаг доли выключен: сделки таблицу не двигают, но пересчёт всё равно сверяет вход.
    assert shifted == first
    seen = calls["factor"]
    assert sim._position_table("ТК1") == shifted
    assert calls["factor"] == seen
    sim._position_cache.clear()
    rebuilt = sim._position_table("ТК1")
    assert calls["factor"] > seen
    assert rebuilt == shifted
    carrier = engine.scenario.find_company("ТК1")
    assert carrier.cost_rub_per_km is not None
    engine.scenario = replace(
        engine.scenario,
        companies=tuple(
            replace(company, cost_rub_per_km=carrier.cost_rub_per_km + 5) if company.company_id == "ТК1" else company
            for company in engine.scenario.companies
        ),
    )
    sim._position_memo = False
    plain = sim._position_table("ТК1")
    sim._position_memo = True
    sim._position_hot.clear()
    assert sim._position_table("ТК1") == plain
    assert plain != first
    empty = sim._position_table("Эксп1")
    assert empty == (PositionTable({}, frozenset()), {})
    company_calls = calls["company"]
    assert sim._position_table("Эксп1") == empty
    assert calls["company"] == company_calls


def test_plan_trip_repeats_until_the_slot_or_scenario_changes(engine: WorldEngine) -> None:
    truck = engine.trucks["ТК1-1"]
    cargo = _cargo(engine.clock.now)
    first = plan_trip(engine, truck, cargo)
    assert first is not None
    assert plan_trip(engine, truck, cargo) is first
    truck.bindings.append(Binding("C-HOLD", "msk", "kzn", first.depart_at, first.unload_end))
    second = plan_trip(engine, truck, cargo)
    assert second is not first
    engine._memo_trips = False  # type: ignore[attr-defined]
    assert plan_trip(engine, truck, cargo) == second
    engine._memo_trips = True  # type: ignore[attr-defined]
    engine.scenario = replace(engine.scenario, load_unload_hours=0)
    changed = plan_trip(engine, truck, cargo)
    engine._memo_trips = False  # type: ignore[attr-defined]
    assert plan_trip(engine, truck, cargo) == changed
    assert changed != second


def test_second_leg_plan_is_not_the_cached_solo(engine: WorldEngine) -> None:
    """Временная бронь первого плеча меняет слот: план второго не берётся из памяти одиночного рейса."""
    sim = WorldSim(engine, open_default_provider(), seed=engine.seed)
    truck = engine.trucks["ТК1-1"]
    now = engine.clock.now
    first_cargo = _cargo(now, cargo_id="C-OUT", dest="kzn", dest_city_id=80)
    second_cargo = _cargo(now, cargo_id="C-BACK", origin="kzn", origin_city_id=80, dest="msk", dest_city_id=3611)
    solo = plan_trip(engine, truck, second_cargo)
    opening = plan_trip(engine, truck, first_cargo)
    assert opening is not None and solo is not None
    paired = sim.carrier._second_plan(truck, opening, second_cargo)
    assert paired is not None and paired != solo
    assert truck.bindings == []
    again = sim.carrier._second_plan(truck, opening, second_cargo)
    assert again == paired


@pytest.mark.parametrize("seed", [4, 7])
def test_memo_keeps_deals_and_profit(tmp_path: Path, seed: int) -> None:
    horizon_days = DAYS
    plain = _run(tmp_path, f"plain-{seed}", seed, memo=False, days=horizon_days)
    memo = _run(tmp_path, f"memo-{seed}", seed, memo=True, days=horizon_days)
    assert plain[0], "прогон без памяти не пустой"
    assert len(plain[0]) >= 8
    assert memo[0] == plain[0]
    assert memo[1] == plain[1]
    assert memo[2] == plain[2]
    assert memo[3] == plain[3]


def _run(
    tmp_path: Path, name: str, seed: int, *, memo: bool, days: int
) -> tuple[list[tuple], list[tuple], tuple, tuple]:
    with WorldEngine(load_scenario(), seed=seed, db_path=tmp_path / f"{name}.sqlite") as engine:
        engine._memo_trips = memo  # type: ignore[attr-defined]
        sim = WorldSim(engine, open_default_provider(), seed=seed)
        sim._position_memo = memo
        sim.carrier._margin_memo = memo
        sim.run_until(engine.clock.start + timedelta(days=days))
        deals = sorted(
            (
                deal.created_at,
                deal.cargo_id,
                deal.kind,
                deal.carrier_id,
                deal.customer_id,
                deal.truck_id,
                deal.carrier_rate_rub,
                deal.customer_price_rub,
                deal.pair_cargo_id,
                deal.position_rub,
            )
            for deal in sim.deals.values()
        )
        messages = [
            (message.sim_at, message.conversation_id, message.envelope.get("type") if message.envelope else None)
            for message in sim.bus.messages.values()
        ]
        profits = tuple(
            (company.company_id, sim.earned_profit(company.company_id), sim.expected_profit(company.company_id))
            for company in engine.scenario.companies
        )
        summary = sim.summary()
        totals = (summary.created, summary.delivered, summary.expired, summary.open, summary.loaded_km, summary.empty_km)
        return deals, messages, profits, totals
