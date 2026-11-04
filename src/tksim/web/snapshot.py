"""Снимок мира для браузера. Координаты кадров сюда не кладутся.

Позицию машины считает страница по отрезкам рейса и якорю часов.
Ночь в этих отрезках — ожидание, не движение.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from tksim.cargo.model import Cargo
from tksim.labels import labels_payload
from tksim.rates.snapshot import rates_status
from tksim.sim.planner import TripPlan
from tksim.sim.runner import WorldSim
from tksim.web.pulse import DialogPulse


def trip_segments(plan: TripPlan, cargo: Cargo) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if plan.origin_city != cargo.origin and plan.depart_at < plan.arrive_pickup:
        rows.append(_segment("move", plan.depart_at, plan.arrive_pickup, plan.origin_city, cargo.origin, empty=True))
    if plan.arrive_pickup < plan.load_end:
        rows.append(_segment("hold", plan.arrive_pickup, plan.load_end, cargo.origin, cargo.origin, empty=False))
    if plan.load_end < plan.arrive_dest:
        rows.append(_segment("move", plan.load_end, plan.arrive_dest, cargo.origin, cargo.dest, empty=False))
    if plan.arrive_dest < plan.unload_end:
        rows.append(_segment("hold", plan.arrive_dest, plan.unload_end, cargo.dest, cargo.dest, empty=False))
    return rows


def build_snapshot(sim: WorldSim, *, pulse: DialogPulse | None = None) -> dict[str, Any]:
    scenario = sim.engine.scenario
    clock = sim.engine.clock
    now = clock.now
    companies = []
    for company in scenario.companies:
        own_trucks = [truck for truck in sim.engine.trucks.values() if truck.company_id == company.company_id]
        visible = [cargo for cargo in sim.cargos.values() if company.company_id in cargo.visibility]
        deals = [deal for deal in sim.deals.values() if company.company_id in {deal.customer_id, deal.carrier_id}]
        running = {"assigned", "loading", "in_transit"}
        open_cargos = sum(
            1 for cargo in visible if cargo.state in {"new", "searching"} and cargo.cargo_id not in sim.deals
        )
        side = "customer_id" if company.kind == "forwarder" else "carrier_id"
        active_trips = sum(
            1
            for deal in deals
            if getattr(deal, side) == company.company_id
            and sim.cargos.get(deal.cargo_id) is not None
            and sim.cargos[deal.cargo_id].state in running
        )
        incoming, outgoing = (0, 0) if pulse is None else pulse.counts(company.company_id, sim_now=now)
        companies.append(
            {
                "id": company.company_id,
                "name": company.name,
                "kind": company.kind,
                "color": company.color,
                "home": company.home_city,
                "earned_rub": sim.earned_profit(company.company_id),
                "expected_rub": sim.expected_profit(company.company_id),
                "fixed_cost_rub_per_month": company.fixed_cost_rub_per_month,
                "dialogs_in": incoming,
                "dialogs_out": outgoing,
                "counts": {
                    "trucks": len(own_trucks),
                    "free": sum(1 for truck in own_trucks if truck.state == "free"),
                    "cargos": sum(1 for cargo in visible if cargo.state not in {"delivered", "expired"}),
                    "deals": len(deals),
                    "open_cargos": open_cargos,
                    "active_trips": active_trips,
                },
            }
        )
    trucks = []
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
    free: dict[str, dict[str, int]] = {}
    for truck in sim.engine.trucks.values():
        if truck.state == "free" and truck.parked:
            free.setdefault(truck.city, {})
            free[truck.city][truck.company_id] = free[truck.city].get(truck.company_id, 0) + 1
    open_by_city: dict[str, dict[str, int]] = {}
    for cargo in sim.cargos.values():
        if cargo.state in {"new", "searching"} and cargo.cargo_id not in sim.deals:
            owner = cargo.owner_company_id or "shared"
            row = open_by_city.setdefault(cargo.origin, {})
            row[owner] = row.get(owner, 0) + 1
    rates = rates_status(sim.provider)
    return {
        "labels": labels_payload(),
        "bus_mode": sim.engine.bus_mode,
        "rates": rates["kind"],
        "rates_label": rates["label"],
        "rates_captured_on": rates["captured_on"],
        "clock": {
            "sim_now": now.isoformat(),
            "accel": clock.accel,
            "paused": clock.paused,
            "presets": sorted(scenario.speed.presets),
            "day_start": scenario.day_start.strftime("%H:%M"),
            "day_end": scenario.day_end.strftime("%H:%M"),
            "dialog_cutoff_min": scenario.dialog_cutoff_min,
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
                "load_from": cargo.load_from.isoformat(),
                "load_to": cargo.load_to.isoformat(),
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
                "rate_rub": deal.carrier_rate_rub,
                "money": sim.deal_money(deal.cargo_id),
                "pair_cargo_id": deal.pair_cargo_id,
                "pair_deal_id": deal.pair_deal_id,
            }
            for deal in sim.deals.values()
        ],
        "free_by_city": free,
        "open_cargos_by_city": open_by_city,
        "trips": _trip_rows(sim, now),
        "daily_call": None if sim.daily_call is None else dict(sim.daily_call),
    }


def _trip_rows(sim: WorldSim, now: datetime) -> list[dict[str, Any]]:
    """Активные рейсы и недавно завершённые (по unload_end)."""
    active: list[dict[str, Any]] = []
    done: list[dict[str, Any]] = []
    for cargo_id, plan in sim.plans.items():
        cargo = sim.cargos.get(cargo_id)
        if cargo is None:
            continue
        truck = sim.engine.trucks.get(plan.truck_id)
        company_id = None if truck is None else truck.company_id
        if cargo.state == "delivered":
            status = "delivered"
            bucket = done
        elif cargo.state == "expired":
            continue
        elif plan.depart_at <= now < plan.unload_end or cargo.state in {"assigned", "loading", "in_transit"}:
            if now < plan.load_end:
                status = "loading" if now >= plan.arrive_pickup else "to_pickup"
            elif now < plan.arrive_dest:
                status = "in_transit"
            else:
                status = "unloading"
            bucket = active
        else:
            continue
        deal = sim.deals.get(cargo_id)
        bucket.append(
            {
                "truck_id": plan.truck_id,
                "company_id": company_id,
                "cargo_id": cargo_id,
                "origin": cargo.origin,
                "dest": cargo.dest,
                "empty": plan.origin_city != cargo.origin and now < plan.arrive_pickup,
                "status": status,
                "depart_at": plan.depart_at.isoformat(),
                "arrive_at": plan.arrive_dest.isoformat(),
                "unload_end": plan.unload_end.isoformat(),
                "pair_cargo_id": None if deal is None else deal.pair_cargo_id,
                "pair_deal_id": None if deal is None else deal.pair_deal_id,
            }
        )
    active.sort(key=lambda row: row["arrive_at"])
    done.sort(key=lambda row: row["unload_end"], reverse=True)
    return active + done[:20]


def _active_segments(sim: WorldSim, truck_id: str, now: datetime) -> list[dict[str, Any]]:
    for cargo_id, plan in sim.plans.items():
        if plan.truck_id != truck_id or not (plan.depart_at <= now < plan.unload_end):
            continue
        cargo = sim.cargos.get(cargo_id)
        if cargo is None:
            continue
        return trip_segments(plan, cargo)
    return []


def _segment(kind: str, start: datetime, end: datetime, origin: str, dest: str, *, empty: bool) -> dict[str, Any]:
    return {
        "kind": kind,
        "empty": empty,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "origin": origin,
        "dest": dest,
    }
