"""Снимок мира для браузера. Координаты кадров сюда не кладутся.

Позицию машины считает страница по отрезкам рейса и якорю часов.
Ночь в этих отрезках — ожидание, не движение.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from tksim.cargo.model import Cargo
from tksim.labels import labels_payload
from tksim.rates.quote import LADDER_TONNAGE_T
from tksim.rates.snapshot import rates_status
from tksim.sim.planner import TripPlan
from tksim.sim.runner import WorldSim
from tksim.web.pulse import DialogPulse
from tksim.web.stats import build_stats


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
    ati: dict[tuple[int, int, str, float], float | None] = {}
    trip_rows = _trip_rows(sim, now)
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
        "cargos": [_cargo_row(sim, cargo, ati) for cargo in sim.cargos.values()],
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
        "trips": _panel_trips(trip_rows),
        "freight": _freight(sim, trip_rows, ati),
        "stats": build_stats(sim, now),
        "daily_call": None if sim.daily_call is None else dict(sim.daily_call),
    }


def _ati_average(
    sim: WorldSim,
    origin: str,
    dest: str,
    *,
    body_type: str,
    weight_t: float,
    cache: dict[tuple[int, int, str, float], float | None],
) -> float | None:
    """Средняя ATI направленной пары из провайдера (снимок или демо-фикстура). Нет числа — None, без выдумки."""
    try:
        from_city_id = sim.engine.scenario.city(origin).city_id
        to_city_id = sim.engine.scenario.city(dest).city_id
    except KeyError:
        return None
    key = (from_city_id, to_city_id, body_type, weight_t)
    if key not in cache:
        cache[key] = sim.provider.quote(
            from_city_id=from_city_id,
            to_city_id=to_city_id,
            body_type=body_type,
            weight_t=weight_t,
        ).usable_average()
    return cache[key]


def _vs_avg(price: float | None, mean: float | None) -> float | None:
    if price is None or mean is None or mean == 0:
        return None
    return (float(price) - mean) / mean * 100.0


def _direction_averages(cargos: Iterable[Cargo]) -> dict[tuple[str, str], tuple[float, int]]:
    """Средняя ставка направленной пары — среднее price_rub грузов этого прогона, у которых ставка есть.

    Груз без ставки в среднее не входит и сам по себе ставку не создаёт.
    """
    buckets: dict[tuple[str, str], list[float]] = {}
    for cargo in cargos:
        if cargo.price_rub is None:
            continue
        buckets.setdefault((cargo.origin, cargo.dest), []).append(float(cargo.price_rub))
    return {pair: (sum(values) / len(values), len(values)) for pair, values in buckets.items()}


def _average(averages: dict[tuple[str, str], tuple[float, int]], origin: str, dest: str) -> tuple[float | None, int]:
    found = averages.get((origin, dest))
    if found is None:
        return None, 0
    return found


def _cargo_row(
    sim: WorldSim,
    cargo: Cargo,
    cache: dict[tuple[int, int, str, float], float | None],
) -> dict[str, Any]:
    mean = _ati_average(
        sim,
        cargo.origin,
        cargo.dest,
        body_type=cargo.body_type,
        weight_t=cargo.weight_t,
        cache=cache,
    )
    updated = cargo.updated_at or cargo.created_at
    return {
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
        "created_at": cargo.created_at.isoformat(),
        "updated_at": updated.isoformat(),
        "avg_rub": mean,
        "vs_avg_pct": _vs_avg(cargo.price_rub, mean),
    }


def _freight(
    sim: WorldSim,
    trip_rows: list[dict[str, Any]],
    cache: dict[tuple[int, int, str, float], float | None],
) -> dict[str, Any]:
    """Сводка вкладки «Грузы и рейсы»: доли направлений этого прогона и три списка рейсов."""
    cargos = list(sim.cargos.values())
    created = len(cargos)
    delivered = sum(1 for cargo in cargos if cargo.state == "delivered")
    expired = sum(1 for cargo in cargos if cargo.state == "expired")
    directions = sim.generator.directions
    total_weight = sum(directions.weights)
    averages = _direction_averages(cargos)
    counts: dict[tuple[str, str], int] = {}
    for cargo in cargos:
        pair = (cargo.origin, cargo.dest)
        counts[pair] = counts.get(pair, 0) + 1
    direction_rows: list[dict[str, Any]] = []
    for origin, dest in counts:
        count = counts[(origin, dest)]
        weight = directions.weight(origin, dest)
        run_mean, samples = _average(averages, origin, dest)
        ati_mean = _ati_average(
            sim,
            origin,
            dest,
            body_type="tent",
            weight_t=LADDER_TONNAGE_T,
            cache=cache,
        )
        direction_rows.append(
            {
                "origin": origin,
                "dest": dest,
                "count": count,
                "share_pct": None if created == 0 else 100.0 * count / created,
                "weight": weight,
                "weight_pct": None if total_weight == 0 else 100.0 * weight / total_weight,
                "avg_rub": run_mean,
                "samples": samples,
                "ati_avg_rub": ati_mean,
            }
        )
    direction_rows.sort(key=lambda row: (-row["count"], -row["weight"], row["origin"], row["dest"]))
    live = [_cargo_row(sim, cargo, cache) for cargo in cargos if cargo.state not in {"delivered", "expired"}]
    live.sort(key=lambda row: (row["updated_at"], row["id"]), reverse=True)
    summary = sim.summary()
    phases: dict[str, list[dict[str, Any]]] = {"in_transit": [], "waiting": [], "completed": []}
    for row in trip_rows:
        phases[row["phase"]].append(row)
    phases["in_transit"].sort(key=lambda row: row["arrive_at"])
    phases["waiting"].sort(key=lambda row: row["depart_at"])
    phases["completed"].sort(key=lambda row: row["unload_end"], reverse=True)
    return {
        "cargos": {
            "created": created,
            "open": created - delivered - expired,
            "new": sum(1 for cargo in cargos if cargo.state == "new"),
            "searching": sum(1 for cargo in cargos if cargo.state == "searching"),
            "assigned": sum(1 for cargo in cargos if cargo.state == "assigned"),
            "loading": sum(1 for cargo in cargos if cargo.state == "loading"),
            "in_transit": sum(1 for cargo in cargos if cargo.state == "in_transit"),
            "delivered": delivered,
            "expired": expired,
            "with_rate": sum(1 for cargo in cargos if cargo.price_rub is not None),
            "without_rate": sum(1 for cargo in cargos if cargo.price_rub is None),
            "shared": sum(1 for cargo in cargos if cargo.shared),
        },
        "directions": direction_rows,
        "live": live,
        "trips": {
            "in_transit": len(phases["in_transit"]),
            "waiting": len(phases["waiting"]),
            "completed": len(phases["completed"]),
            "loaded_km": summary.loaded_km,
            "empty_km": summary.empty_km,
            "empty_share_pct": summary.empty_share * 100.0,
            "utilization_pct": summary.utilization * 100.0,
            "in_transit_rows": phases["in_transit"],
            "waiting_rows": phases["waiting"],
            "completed_rows": phases["completed"],
        },
    }


def _trip_rows(sim: WorldSim, now: datetime) -> list[dict[str, Any]]:
    """Все рейсы прогона, кроме снятых. Карта берёт из них активные и 20 последних завершённых."""
    rows: list[dict[str, Any]] = []
    for cargo_id, plan in sim.plans.items():
        cargo = sim.cargos.get(cargo_id)
        if cargo is None or cargo.state == "expired":
            continue
        truck = sim.engine.trucks.get(plan.truck_id) or sim.engine.retired_trucks.get(plan.truck_id)
        company_id = None if truck is None else truck.company_id
        if cargo.state == "delivered":
            status = "delivered"
        elif plan.depart_at <= now < plan.unload_end or cargo.state in {"assigned", "loading", "in_transit"}:
            if now < plan.load_end:
                status = "loading" if now >= plan.arrive_pickup else "to_pickup"
            elif now < plan.arrive_dest:
                status = "in_transit"
            else:
                status = "unloading"
        else:
            continue
        deal = sim.deals.get(cargo_id)
        rows.append(
            {
                "truck_id": plan.truck_id,
                "company_id": company_id,
                "cargo_id": cargo_id,
                "origin": cargo.origin,
                "dest": cargo.dest,
                "empty": plan.origin_city != cargo.origin and now < plan.arrive_pickup,
                "status": status,
                "phase": _trip_phase(status, now, plan.depart_at),
                "from_city": plan.origin_city,
                "deadhead_km": plan.deadhead_km,
                "loaded_km": plan.loaded_km,
                "depart_at": plan.depart_at.isoformat(),
                "arrive_pickup": plan.arrive_pickup.isoformat(),
                "load_start": plan.load_start.isoformat(),
                "load_end": plan.load_end.isoformat(),
                "arrive_at": plan.arrive_dest.isoformat(),
                "unload_end": plan.unload_end.isoformat(),
                "customer_id": None if deal is None else deal.customer_id,
                "carrier_id": None if deal is None else deal.carrier_id,
                "kind": None if deal is None else deal.kind,
                "price_rub": None if deal is None else deal.customer_price_rub,
                "rate_rub": None if deal is None else deal.carrier_rate_rub,
                "money": [] if deal is None else sim.deal_money(cargo_id),
                "pair_cargo_id": None if deal is None else deal.pair_cargo_id,
                "pair_deal_id": None if deal is None else deal.pair_deal_id,
            }
        )
    return rows


def _trip_phase(status: str, now: datetime, depart_at: datetime) -> str:
    """В пути — машина уже едет. Ожидание — стоит или ещё не выехала. Завершён — доставлен."""
    if status == "delivered":
        return "completed"
    if status == "in_transit":
        return "in_transit"
    if status in {"loading", "unloading"}:
        return "waiting"
    if status == "to_pickup" and now >= depart_at:
        return "in_transit"
    return "waiting"


def _panel_trips(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Как раньше на карте: активные по прибытию, затем 20 последних завершённых."""
    active = [row for row in rows if row["phase"] != "completed"]
    done = [row for row in rows if row["phase"] == "completed"]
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
