"""Снимок мира для браузера. Координаты кадров сюда не кладутся.

Позицию машины считает страница по отрезкам рейса и якорю часов.
Ночь в этих отрезках — ожидание, не движение.
"""

from __future__ import annotations

from tksim.cargo.model import Cargo
from tksim.rates.snapshot import rates_status
from tksim.sim.planner import TripPlan
from tksim.sim.runner import WorldSim


def trip_segments(plan: TripPlan, cargo: Cargo) -> list[dict]:
    rows: list[dict] = []
    if plan.origin_city != cargo.origin and plan.depart_at < plan.arrive_pickup:
        rows.append(
            _segment("move", plan.depart_at, plan.arrive_pickup, plan.origin_city, cargo.origin, empty=True)
        )
    if plan.arrive_pickup < plan.load_end:
        rows.append(_segment("hold", plan.arrive_pickup, plan.load_end, cargo.origin, cargo.origin, empty=False))
    if plan.load_end < plan.arrive_dest:
        rows.append(_segment("move", plan.load_end, plan.arrive_dest, cargo.origin, cargo.dest, empty=False))
    if plan.arrive_dest < plan.unload_end:
        rows.append(_segment("hold", plan.arrive_dest, plan.unload_end, cargo.dest, cargo.dest, empty=False))
    return rows


def build_snapshot(sim: WorldSim) -> dict:
    scenario = sim.engine.scenario
    clock = sim.engine.clock
    now = clock.now
    companies = []
    for company in scenario.companies:
        own_trucks = [truck for truck in sim.engine.trucks.values() if truck.company_id == company.company_id]
        visible = [cargo for cargo in sim.cargos.values() if company.company_id in cargo.visibility]
        deals = [
            deal
            for deal in sim.deals.values()
            if company.company_id in {deal.customer_id, deal.carrier_id}
        ]
        companies.append(
            {
                "id": company.company_id,
                "name": company.name,
                "kind": company.kind,
                "color": company.color,
                "home": company.home_city,
                "counts": {
                    "trucks": len(own_trucks),
                    "free": sum(1 for truck in own_trucks if truck.state == "free"),
                    "cargos": sum(1 for cargo in visible if cargo.state not in {"delivered", "expired"}),
                    "deals": len(deals),
                },
            }
        )
    trucks = []
    trips = []
    for truck in sim.engine.trucks.values():
        segments = _active_segments(sim, truck.truck_id, now)
        trucks.append(
            {
                "id": truck.truck_id,
                "company_id": truck.company_id,
                "state": truck.state,
                "city": truck.city,
                "parked": truck.parked,
                "cargo_id": truck.cargo_id,
                "segments": segments,
            }
        )
        moving = next((segment for segment in segments if segment["kind"] == "move"), None)
        if moving is not None:
            trips.append(
                {
                    "truck_id": truck.truck_id,
                    "company_id": truck.company_id,
                    "cargo_id": truck.cargo_id,
                    "origin": moving["origin"],
                    "dest": moving["dest"],
                    "empty": moving["empty"],
                }
            )
    free: dict[str, dict[str, int]] = {}
    for truck in sim.engine.trucks.values():
        if truck.state == "free" and truck.parked:
            free.setdefault(truck.city, {})
            free[truck.city][truck.company_id] = free[truck.city].get(truck.company_id, 0) + 1
    rates = rates_status(sim.provider)
    return {
        "bus_mode": sim.engine.bus_mode,
        "rates": rates["kind"],
        "rates_label": rates["label"],
        "rates_captured_on": rates["captured_on"],
        "clock": {
            "sim_now": now.isoformat(),
            "accel": clock.accel,
            "paused": clock.paused,
            "presets": sorted(scenario.speed.presets),
            "night_start": scenario.night_start.strftime("%H:%M"),
            "night_end": scenario.night_end.strftime("%H:%M"),
        },
        "cities": [
            {
                "code": city.sim_code,
                "name": city.name,
                "lat": city.lat,
                "lon": city.lon,
            }
            for city in scenario.cities
        ],
        "companies": companies,
        "trucks": trucks,
        "cargos": [
            {
                "id": cargo.cargo_id,
                "owner": cargo.owner_company_id,
                "visibility": list(cargo.visibility),
                "origin": cargo.origin,
                "dest": cargo.dest,
                "state": cargo.state,
                "price_rub": cargo.price_rub,
                "shared": cargo.shared,
                "weight_t": cargo.weight_t,
                "volume_m3": cargo.volume_m3,
            }
            for cargo in sim.cargos.values()
        ],
        "deals": [
            {
                "id": deal.deal_id,
                "kind": deal.kind,
                "cargo_id": deal.cargo_id,
                "customer_id": deal.customer_id,
                "carrier_id": deal.carrier_id,
                "truck_id": deal.truck_id,
                "price_rub": deal.customer_price_rub,
            }
            for deal in sim.deals.values()
        ],
        "free_by_city": free,
        "trips": trips,
    }


def _active_segments(sim: WorldSim, truck_id: str, now) -> list[dict]:
    for cargo_id, plan in sim.plans.items():
        if plan.truck_id != truck_id or not (plan.depart_at <= now < plan.unload_end):
            continue
        cargo = sim.cargos.get(cargo_id)
        if cargo is None:
            continue
        return trip_segments(plan, cargo)
    return []


def _segment(kind: str, start, end, origin: str, dest: str, *, empty: bool) -> dict:
    return {
        "kind": kind,
        "empty": empty,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "origin": origin,
        "dest": dest,
    }
