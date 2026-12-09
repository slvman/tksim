"""План рейса: порожний подгон, стоянка на погрузке, путь по рабочим часам, стоянка на выгрузке.

Километры не зависят от стоянки. Погрузка и разгрузка режутся по рабочим суткам
(`same_day_load` / `same_day_unload`): путь по-прежнему перескакивает ночь через `add_work`.
"""

from __future__ import annotations

import weakref
from dataclasses import dataclass
from datetime import datetime

from tksim.cargo.model import Cargo
from tksim.world.engine import TruckRuntime, WorldEngine
from tksim.world.movement import add_work, same_day_load, same_day_unload
from tksim.world.routing import arrive_at


@dataclass(frozen=True, slots=True)
class TripPlan:
    cargo_id: str
    truck_id: str
    origin_city: str
    dest_city: str
    deadhead_km: int
    loaded_km: int
    depart_at: datetime
    arrive_pickup: datetime
    load_start: datetime
    load_end: datetime
    arrive_dest: datetime
    unload_end: datetime


# План при тех же часах, сценарии и слоте машины. Часы или сценарий сменились — словарь сбрасывается.
# Сценарий держим ссылкой: новый объект не должен совпасть по адресу со старым.
type _TripKey = tuple[object, ...]
type _TripCache = dict[_TripKey, TripPlan | None]
_PLAN_CACHE: weakref.WeakKeyDictionary[WorldEngine, tuple[datetime, object, _TripCache]] = weakref.WeakKeyDictionary()


def load_deadline(engine: WorldEngine, cargo: Cargo) -> datetime:
    """До какого момента груз ещё можно погрузить: срок снятия от появления."""
    scenario = engine.scenario
    return add_work(
        cargo.created_at,
        scenario.cargo.expire_days * scenario.day_seconds,
        day_start=scenario.day_start,
        day_end=scenario.day_end,
    )


def plan_trip(engine: WorldEngine, truck: TruckRuntime, cargo: Cargo) -> TripPlan | None:
    """Рейс машины под груз. Повтор с тем же слотом, часами и сценарием отдаёт тот же план.

    Слот — город и момент, с которых машина свободна. Временная бронь второго плеча меняет слот,
    поэтому план пары не подменяется планом одного рейса. ``engine._memo_trips = False`` считает заново.
    """
    slot = _free_slot(engine, truck)
    if not getattr(engine, "_memo_trips", True):
        return _plan_from_slot(engine, truck, cargo, slot)
    cache = _trip_cache(engine)
    key = _trip_key(truck, cargo, slot)
    if key in cache:
        return cache[key]
    plan = _plan_from_slot(engine, truck, cargo, slot)
    cache[key] = plan
    return plan


def _trip_cache(engine: WorldEngine) -> _TripCache:
    now = engine.clock.now
    scenario = engine.scenario
    stored = _PLAN_CACHE.get(engine)
    if stored is None or stored[0] != now or stored[1] is not scenario:
        cache: _TripCache = {}
        _PLAN_CACHE[engine] = (now, scenario, cache)
        return cache
    return stored[2]


def _trip_key(
    truck: TruckRuntime, cargo: Cargo, slot: tuple[str, datetime] | None
) -> _TripKey:
    free: tuple[object, ...] = () if slot is None else slot
    return (truck.truck_id, free, cargo.cargo_id, cargo.origin, cargo.dest, cargo.created_at)


def _plan_from_slot(
    engine: WorldEngine, truck: TruckRuntime, cargo: Cargo, slot: tuple[str, datetime] | None
) -> TripPlan | None:
    if slot is None:
        return None
    location, free_at = slot
    scenario = engine.scenario
    deadline = load_deadline(engine, cargo)
    arrive_pickup = arrive_at(scenario, free_at, location, cargo.origin)
    if arrive_pickup > deadline:
        return None
    # Одна длительность — стоянка на погрузке и отдельно такая же на выгрузке.
    # Каждая режется по рабочим суткам: погрузка не начинается, если не кончается сегодня,
    # разгрузка кончается сегодня, даже если часов меньше. Ноль часов — мгновенно. Окна нет:
    # встать под погрузку можно в любой момент рабочего дня до снятия груза.
    dwell = scenario.load_unload_hours * 3600
    load_start, load_end = same_day_load(
        max(arrive_pickup, engine.clock.now),
        dwell,
        day_start=scenario.day_start,
        day_end=scenario.day_end,
    )
    if load_start > deadline:
        return None
    arrive_dest = arrive_at(scenario, load_end, cargo.origin, cargo.dest)
    unload_end = same_day_unload(
        arrive_dest,
        dwell,
        day_start=scenario.day_start,
        day_end=scenario.day_end,
    )
    if location == cargo.origin:
        depart_at = load_start
    else:
        depart_at = free_at
    if depart_at < engine.clock.now or unload_end <= depart_at:
        return None
    return TripPlan(
        cargo_id=cargo.cargo_id,
        truck_id=truck.truck_id,
        origin_city=location,
        dest_city=cargo.dest,
        deadhead_km=_km(engine, location, cargo.origin),
        loaded_km=_km(engine, cargo.origin, cargo.dest),
        depart_at=depart_at,
        arrive_pickup=arrive_pickup,
        load_start=load_start,
        load_end=load_end,
        arrive_dest=arrive_dest,
        unload_end=unload_end,
    )


def _free_slot(engine: WorldEngine, truck: TruckRuntime) -> tuple[str, datetime] | None:
    now = engine.clock.now
    if (
        sum(1 for binding in truck.bindings if binding.end > now)
        >= engine.scenario.find_company(truck.company_id).policy.max_open_trips
    ):
        return None
    if not truck.bindings:
        return truck.city, now
    last = max(truck.bindings, key=lambda binding: binding.end)
    if last.end <= now:
        return last.dest, now
    return last.dest, last.end


def idle_since(engine: WorldEngine, truck: TruckRuntime) -> datetime:
    ended = [binding.end for binding in truck.bindings if binding.end <= engine.clock.now]
    if not ended:
        return engine.clock.start
    return max(ended)


def _km(engine: WorldEngine, origin: str, dest: str) -> int:
    if origin == dest:
        return 0
    return engine.scenario.lane(origin, dest).km
