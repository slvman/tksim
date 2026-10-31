"""План рейса: порожний подгон, погрузка, путь с ночным схлопыванием, выгрузка."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from tksim.cargo.model import Cargo
from tksim.world.engine import TruckRuntime, WorldEngine
from tksim.world.routing import arrive_at, service_hours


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


def plan_trip(engine: WorldEngine, truck: TruckRuntime, cargo: Cargo) -> TripPlan | None:
    slot = _free_slot(engine, truck)
    if slot is None:
        return None
    location, free_at = slot
    scenario = engine.scenario
    arrive_pickup = arrive_at(scenario, free_at, location, cargo.origin)
    if arrive_pickup > cargo.load_to:
        return None
    load_start = max(arrive_pickup, cargo.load_from, engine.clock.now)
    if load_start > cargo.load_to:
        return None
    load_delta, unload_delta = service_hours(scenario)
    load_end = load_start + load_delta
    arrive_dest = arrive_at(scenario, load_end, cargo.origin, cargo.dest)
    unload_end = arrive_dest + unload_delta
    if unload_end > cargo.deliver_by:
        return None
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
    if sum(1 for binding in truck.bindings if binding.end > now) >= 2:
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
