"""Погрузка целиком в одни рабочие сутки, разгрузка не переносится на следующее утро."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time

from test_phase1_sim import _cargo
from tksim.rates.provider import GapRateProvider
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.world.clock import MSK
from tksim.world.engine import WorldEngine
from tksim.world.movement import add_work, same_day_load, same_day_unload, work_between

DAY = {"day_start": time(8, 0), "day_end": time(18, 0)}
LATE = datetime(2026, 11, 2, 17, 0, tzinfo=MSK)
MORNING = datetime(2026, 11, 3, 8, 0, tzinfo=MSK)


def test_unload_ends_today_when_two_hours_do_not_fit() -> None:
    """17:00 + 2 ч раньше уезжали на 09:00 следующего дня. Теперь конец — 18:00."""
    spilled = add_work(LATE, 2 * 3600, **DAY)
    assert spilled == datetime(2026, 11, 3, 9, 0, tzinfo=MSK)
    assert same_day_unload(LATE, 2 * 3600, **DAY) == datetime(2026, 11, 2, 18, 0, tzinfo=MSK)
    # Ровно двух часов хватает: 16:00–18:00, на утро не уезжает.
    fits = datetime(2026, 11, 2, 16, 0, tzinfo=MSK)
    assert same_day_unload(fits, 2 * 3600, **DAY) == datetime(2026, 11, 2, 18, 0, tzinfo=MSK)
    earlier = datetime(2026, 11, 2, 15, 0, tzinfo=MSK)
    assert same_day_unload(earlier, 2 * 3600, **DAY) == datetime(2026, 11, 2, 17, 0, tzinfo=MSK)


def test_unload_on_the_day_boundary_does_not_open_the_next_morning() -> None:
    close = datetime(2026, 11, 2, 18, 0, tzinfo=MSK)
    assert same_day_unload(close, 2 * 3600, **DAY) == close
    assert same_day_unload(LATE, 0, **DAY) == LATE


def test_load_moves_to_the_next_morning_when_it_would_not_finish_today() -> None:
    start, end = same_day_load(LATE, 2 * 3600, **DAY)
    assert (start, end) == (MORNING, datetime(2026, 11, 3, 10, 0, tzinfo=MSK))
    # Минуты не хватает — тоже следующее утро, а не обрубок.
    short = datetime(2026, 11, 2, 16, 1, tzinfo=MSK)
    assert same_day_load(short, 2 * 3600, **DAY)[0] == MORNING
    fits = datetime(2026, 11, 2, 16, 0, tzinfo=MSK)
    assert same_day_load(fits, 2 * 3600, **DAY) == (fits, datetime(2026, 11, 2, 18, 0, tzinfo=MSK))
    close = datetime(2026, 11, 2, 18, 0, tzinfo=MSK)
    assert same_day_load(close, 2 * 3600, **DAY) == (MORNING, datetime(2026, 11, 3, 10, 0, tzinfo=MSK))
    assert same_day_load(LATE, 0, **DAY) == (LATE, LATE)


def test_dwell_longer_than_the_work_day_stays_inside_one_day() -> None:
    morning = datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
    close = datetime(2026, 11, 2, 18, 0, tzinfo=MSK)
    assert same_day_load(morning, 12 * 3600, **DAY) == (morning, close)
    mid = datetime(2026, 11, 2, 10, 0, tzinfo=MSK)
    assert same_day_load(mid, 12 * 3600, **DAY) == (MORNING, datetime(2026, 11, 3, 18, 0, tzinfo=MSK))
    assert same_day_unload(mid, 12 * 3600, **DAY) == close


def test_late_same_city_load_starts_next_morning_and_keeps_kilometres(engine: WorldEngine) -> None:
    engine.advance_to(LATE)
    truck = engine.trucks["ТК1-1"]
    assert truck.city == "msk"
    cargo = _cargo(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",))
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    assert plan.deadhead_km == 0
    assert plan.loaded_km == engine.scenario.lane("msk", "kzn").km
    assert plan.load_start == MORNING
    assert plan.load_end == datetime(2026, 11, 3, 10, 0, tzinfo=MSK)
    assert plan.depart_at == plan.load_start
    assert plan.load_start.date() == plan.load_end.date()
    assert plan.unload_end.date() == plan.arrive_dest.date()
    assert plan.unload_end.timetz().replace(tzinfo=None) <= time(18, 0)
    sim = WorldSim(engine, GapRateProvider(), seed=1)
    sim.add_cargo(cargo)
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    binding = truck.bindings[-1]
    assert binding.start == plan.depart_at
    assert binding.end == plan.unload_end
    engine.advance_to(plan.unload_end)
    sim._refresh()
    day = {"day_start": engine.scenario.day_start, "day_end": engine.scenario.day_end}
    loaded, deadhead, _span = sim.truck_time("ТК1-1", plan.unload_end)
    travel = work_between(plan.load_end, plan.arrive_dest, **day)
    load_dwell = work_between(plan.load_start, plan.load_end, **day)
    unload_dwell = work_between(plan.arrive_dest, plan.unload_end, **day)
    assert load_dwell == 2 * 3600
    assert unload_dwell <= 2 * 3600
    assert deadhead == 0
    assert loaded == load_dwell + travel + unload_dwell


def test_unload_is_cut_when_the_truck_arrives_near_the_close(engine: WorldEngine) -> None:
    """Короткий день: после пути разгрузке не хватает двух часов, и она кончается в 10:00."""
    short = replace(engine.scenario, day_end=time(10, 0))
    engine.scenario = short
    engine.clock.set_day(short.day_start, short.day_end)
    truck = engine.trucks["ТК1-1"]
    cargo = _cargo(engine.clock.now, owner_company_id="ТК1", visibility=("ТК1",), dest="yar")
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    assert plan.loaded_km == engine.scenario.lane("msk", "yar").km
    assert plan.load_start == datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
    assert plan.load_end == datetime(2026, 11, 2, 10, 0, tzinfo=MSK)
    assert plan.arrive_dest > plan.load_end
    assert plan.unload_end == plan.arrive_dest.replace(hour=10, minute=0, second=0, microsecond=0)
    assert plan.unload_end.date() == plan.arrive_dest.date()
    day = {"day_start": short.day_start, "day_end": short.day_end}
    assert work_between(plan.arrive_dest, plan.unload_end, **day) < 2 * 3600
    sim = WorldSim(engine, GapRateProvider(), seed=1)
    sim.add_cargo(cargo)
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    assert truck.bindings[-1].end == plan.unload_end


def test_load_postponed_past_the_deadline_is_not_a_plan(engine: WorldEngine) -> None:
    engine.advance_to(LATE)
    cargo = _cargo(engine.clock.now)
    engine.scenario = replace(engine.scenario, cargo=replace(engine.scenario.cargo, expire_days=0))
    assert plan_trip(engine, engine.trucks["ТК1-1"], cargo) is None
