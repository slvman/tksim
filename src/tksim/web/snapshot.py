"""Снимок мира для браузера. Координаты кадров сюда не кладутся.

Позицию машины считает страница по отрезкам рейса и якорю часов.
Ночь в этих отрезках — ожидание, не движение.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any, NamedTuple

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
        live = [cargo for cargo in visible if cargo.state not in {"delivered", "expired"}]
        individual = sum(1 for cargo in live if not cargo.shared)
        lots = sum(1 for cargo in live if cargo.shared)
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
                    "cargos": individual + lots,
                    "cargos_individual": individual,
                    "cargos_lots": lots,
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
    ati: dict[tuple[int, int, str, float], _AtiLane] = {}
    trip_rows = _trip_rows(sim, now)
    stats = build_stats(sim, now)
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
        "freight": _freight(sim, trip_rows, ati, stats["fleet"]["trucks"]),
        "stats": stats,
        "daily_call": None if sim.daily_call is None else dict(sim.daily_call),
    }


class _AtiLane(NamedTuple):
    average: float | None
    min_rub: int | None
    max_rub: int | None


def _ati_lane(
    sim: WorldSim,
    origin: str,
    dest: str,
    *,
    body_type: str,
    weight_t: float,
    cache: dict[tuple[int, int, str, float], _AtiLane],
) -> _AtiLane:
    """Средняя, мин и макс ATI одной пары из того же ответа провайдера.

    Мин и макс — нижняя и верхняя цена за км × расстояние снимка.
    Нет годной средней или нет границы — None, без подстановки.
    """
    try:
        from_city_id = sim.engine.scenario.city(origin).city_id
        to_city_id = sim.engine.scenario.city(dest).city_id
    except KeyError:
        return _AtiLane(None, None, None)
    key = (from_city_id, to_city_id, body_type, weight_t)
    if key not in cache:
        quote = sim.provider.quote(
            from_city_id=from_city_id,
            to_city_id=to_city_id,
            body_type=body_type,
            weight_t=weight_t,
        )
        low, high = quote.bounds_rub()
        cache[key] = _AtiLane(quote.usable_average(), low, high)
    return cache[key]


def _ati_average(
    sim: WorldSim,
    origin: str,
    dest: str,
    *,
    body_type: str,
    weight_t: float,
    cache: dict[tuple[int, int, str, float], _AtiLane],
) -> float | None:
    """Средняя ATI направленной пары из провайдера (снимок или демо-фикстура). Нет числа — None, без выдумки."""
    return _ati_lane(sim, origin, dest, body_type=body_type, weight_t=weight_t, cache=cache).average


def _vs_avg(price: float | None, mean: float | None) -> float | None:
    if price is None or mean is None or mean == 0:
        return None
    return (float(price) - mean) / mean * 100.0


def _direction_averages(cargos: Iterable[Cargo]) -> dict[tuple[str, str], tuple[float, int]]:
    """Средняя ставка направленной пары — среднее price_rub переданных грузов, у которых ставка есть.

    Груз без ставки в среднее не входит и сам по себе ставку не создаёт.
    Для «ставки прогона против ATI» вызывающий передаёт только грузы завершившихся рейсов.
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
    cache: dict[tuple[int, int, str, float], _AtiLane],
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
    deal = sim.deals.get(cargo.cargo_id)
    return {
        "id": cargo.cargo_id,
        "owner": cargo.owner_company_id,
        "visibility": list(cargo.visibility),
        "origin": cargo.origin,
        "dest": cargo.dest,
        "state": cargo.state,
        "carrier_id": None if deal is None else deal.carrier_id,
        "price_rub": cargo.price_rub,
        "shared": cargo.shared,
        "weight_t": cargo.weight_t,
        "volume_m3": cargo.volume_m3,
        "created_at": cargo.created_at.isoformat(),
        "updated_at": updated.isoformat(),
        "avg_rub": mean,
        "vs_avg_pct": _vs_avg(cargo.price_rub, mean),
    }


def _freight(
    sim: WorldSim,
    trip_rows: list[dict[str, Any]],
    cache: dict[tuple[int, int, str, float], _AtiLane],
    fleet: list[dict[str, Any]],
) -> dict[str, Any]:
    """Сводка вкладок «Грузы» и «Рейсы»: доли направлений этого прогона и три списка рейсов."""
    cargos = list(sim.cargos.values())
    created = len(cargos)
    delivered = sum(1 for cargo in cargos if cargo.state == "delivered")
    expired = sum(1 for cargo in cargos if cargo.state == "expired")
    directions = sim.generator.directions
    total_weight = sum(directions.weights)
    # Ставка прогона против ATI — только завершившиеся рейсы (фаза completed: груз доставлен
    # и есть план). Назначенные, в пути и грузы без рейса в среднее не входят.
    completed_ids = {row["cargo_id"] for row in trip_rows if row["phase"] == "completed"}
    averages = _direction_averages(cargo for cargo in cargos if cargo.cargo_id in completed_ids)
    counts: dict[tuple[str, str], int] = {}
    for cargo in cargos:
        pair = (cargo.origin, cargo.dest)
        counts[pair] = counts.get(pair, 0) + 1
    direction_rows: list[dict[str, Any]] = []
    for origin, dest in counts:
        count = counts[(origin, dest)]
        weight = directions.weight(origin, dest)
        run_mean, samples = _average(averages, origin, dest)
        lane = _ati_lane(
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
                "ati_avg_rub": lane.average,
                "ati_min_rub": lane.min_rub,
                "ati_max_rub": lane.max_rub,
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
            "deadhead_time_pct": summary.deadhead_time_share * 100.0,
            "idle_pct": summary.idle_share * 100.0,
            "in_transit_rows": phases["in_transit"],
            "waiting_rows": phases["waiting"],
            "completed_rows": phases["completed"],
            **_trip_stats(sim, trip_rows, fleet),
        },
    }


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _pct(part: float, whole: float) -> float | None:
    return None if whole <= 0 else 100.0 * part / whole


def _money_block(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Деньги рейсов: оборот по цене заказчика, прибыль экспедиторов и ТК с маржой, как в правилах.

    Маржа экспедитора — к его выручке (цене), маржа ТК — к себестоимости.
    """
    lines = [line for row in rows for line in row["money"]]
    forwarder = [line for line in lines if line["role"] == "forwarder"]
    carrier = [line for line in lines if line["role"] == "carrier"]
    fwd_revenue = sum(int(line["revenue_rub"]) for line in forwarder)
    fwd_profit = sum(int(line["profit_rub"]) for line in forwarder)
    tk_cost = sum(int(line["cost_rub"]) for line in carrier)
    tk_profit = sum(int(line["profit_rub"]) for line in carrier)
    return {
        "trips": len(rows),
        "price_rub": sum(int(row["price_rub"] or 0) for row in rows),
        "forwarder_profit_rub": fwd_profit,
        "forwarder_margin_pct": _pct(fwd_profit, fwd_revenue),
        "carrier_revenue_rub": sum(int(line["revenue_rub"]) for line in carrier),
        "carrier_cost_rub": tk_cost,
        "carrier_profit_rub": tk_profit,
        "carrier_margin_pct": _pct(tk_profit, tk_cost),
    }


def _carrier_totals(rows: list[dict[str, Any]]) -> tuple[int, int, int]:
    """Выручка, себестоимость и прибыль ТК по рейсам — по строкам ТК из денег сделки."""
    lines = [line for row in rows for line in row["money"] if line["role"] == "carrier"]
    return (
        sum(int(line["revenue_rub"]) for line in lines),
        sum(int(line["cost_rub"]) for line in lines),
        sum(int(line["profit_rub"]) for line in lines),
    )


def _trip_stats(sim: WorldSim, rows: list[dict[str, Any]], fleet: list[dict[str, Any]]) -> dict[str, Any]:
    """Статистика вкладки «Рейсы»: этапы, пробег, деньги, круги против одиночных рейсов и разбивка по ТК."""
    stages = {key: 0 for key in TRIP_STAGES}
    for row in rows:
        stages[row["stage"]] += 1
    done = [row for row in rows if row["phase"] == "completed"]
    active = [row for row in rows if row["phase"] != "completed"]
    loaded = sum(int(row["loaded_km"]) for row in rows)
    empty = sum(int(row["deadhead_km"]) for row in rows)

    # Круг считается один раз на пару, даже если одно плечо уже доставлено, а второе едет.
    pairs: dict[frozenset[str], dict[str, Any]] = {}
    for row in rows:
        round_trip = row["round_trip"]
        if round_trip is not None:
            pairs.setdefault(frozenset(leg["cargo_id"] for leg in round_trip["legs"]), round_trip)
    in_rounds = [row for row in rows if row["round_trip"] is not None]
    singles = [row for row in rows if row["round_trip"] is None]
    round_cost = sum(int(item["cost_rub"]) for item in pairs.values())
    round_profit = sum(int(item["profit_rub"]) for item in pairs.values())
    _, single_cost, single_profit = _carrier_totals(singles)

    utilization: dict[str, list[float]] = {}
    deadhead_time: dict[str, list[float]] = {}
    idle_time: dict[str, list[float]] = {}
    for truck in fleet:
        utilization.setdefault(truck["company_id"], []).append(float(truck["utilization_pct"]))
        deadhead_time.setdefault(truck["company_id"], []).append(float(truck["deadhead_time_pct"]))
        idle_time.setdefault(truck["company_id"], []).append(float(truck["idle_pct"]))
    carriers: list[dict[str, Any]] = []
    for company in sim.engine.scenario.companies:
        if company.kind != "carrier":
            continue
        own = [row for row in rows if row["company_id"] == company.company_id]
        revenue, cost, profit = _carrier_totals(own)
        earned = sum(
            int(line["profit_rub"])
            for row in own
            for line in row["money"]
            if line["role"] == "carrier" and line["recognized"]
        )
        own_loaded = sum(int(row["loaded_km"]) for row in own)
        own_empty = sum(int(row["deadhead_km"]) for row in own)
        trucks = utilization.get(company.company_id, [])
        carriers.append(
            {
                "id": company.company_id,
                "trucks": len(trucks),
                "active": sum(1 for row in own if row["phase"] != "completed"),
                "completed": sum(1 for row in own if row["phase"] == "completed"),
                "rounds": sum(1 for key in pairs if any(row["cargo_id"] in key for row in own)),
                "loaded_km": own_loaded,
                "empty_km": own_empty,
                "empty_share_pct": _pct(own_empty, own_loaded + own_empty),
                "utilization_pct": sum(trucks) / len(trucks) if trucks else None,
                "deadhead_time_pct": _mean(deadhead_time.get(company.company_id, [])),
                "idle_pct": _mean(idle_time.get(company.company_id, [])),
                "revenue_rub": revenue,
                "cost_rub": cost,
                "profit_rub": profit,
                "earned_rub": earned,
                "expected_rub": profit - earned,
                "margin_pct": _pct(profit, cost),
                "rub_per_km": None if own_loaded + own_empty == 0 else revenue / (own_loaded + own_empty),
            }
        )
    return {
        "stages": stages,
        "trips_total": len(rows),
        "avg_loaded_km": None if not rows else loaded / len(rows),
        "avg_empty_km": None if not rows else empty / len(rows),
        "money": {"completed": _money_block(done), "active": _money_block(active)},
        "rounds": {
            "pairs": len(pairs),
            "trips": len(in_rounds),
            "trip_share_pct": _pct(len(in_rounds), len(rows)),
            "profit_rub": round_profit,
            "cost_rub": round_cost,
            "margin_pct": _pct(round_profit, round_cost),
            "single_trips": len(singles),
            "single_profit_rub": single_profit,
            "single_margin_pct": _pct(single_profit, single_cost),
        },
        "carriers": carriers,
        "role_margin": _role_margin(rows),
    }


def _role_profit(row: dict[str, Any], role: str) -> int:
    return sum(int(line["profit_rub"]) for line in row["money"] if line["role"] == role)


def _direct_rate_pct(row: dict[str, Any]) -> float | None:
    """Прибыль ТК к ставке заказчика. На прямом рейсе ставка — выручка строки ТК.

    Нет ставки или она не больше нуля — процент не считается, это не ноль.
    """
    lines = [line for line in row["money"] if line["role"] == "carrier"]
    if not lines:
        return None
    rate = sum(int(line["revenue_rub"]) for line in lines)
    if rate <= 0:
        return None
    return 100.0 * _role_profit(row, "carrier") / rate


def _profit_shares(forwarder: int, carrier: int) -> tuple[float, float] | None:
    """Доли одной суммы прибыли. Сумма нулевая или отрицательная — доли нет, это не ноль."""
    total = forwarder + carrier
    if total <= 0:
        return None
    forwarder_share = 100.0 * forwarder / total
    return forwarder_share, 100.0 - forwarder_share


def _role_margin(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Доли прибыли на рейсах через экспедитора и средняя прибыль ТК на прямых.

    Суммы — ``profit_rub`` строк сделки, те же, что в статистике рейсов.
    Рейс через экспедитора — в деньгах есть строка экспедитора.
    Прямой — строка ТК есть, строки экспедитора нет (свой парк). Снятые сюда не входят:
    их нет среди рейсов. Завершённые и ещё в деле считаются вместе.

    Доли — по сумме рублей за прогон, не среднее долей рейса: прибыль экспедитора по всем
    рейсам к сумме прибылей экспедитора и ТК, доля ТК — остаток. Поэтому убыточный рейс
    гасится прибыльными, как в итогах ТК, а рейс с почти нулевой суммой прибылей не даёт
    выброса в сотни процентов. Рейсы с убытком ТК считаются отдельно — ``carrier_loss_trips``.
    Доля всё ещё может быть отрицательной: когда сумма прибылей ТК за прогон отрицательная,
    а общая сумма положительная. Это не маржа к цене и не маржа к себестоимости.
    Прямая прибыль — среднее ``profit_rub`` ТК по прямым рейсам, и отдельно среднее прибыли
    к ставке заказчика (выручка той же строки). Нет ставки — рейс в процент не входит.
    Нет рейсов, нет положительной суммы прибылей или нет ставки для процента — пусто, не ноль.
    """
    via: list[dict[str, Any]] = []
    direct: list[dict[str, Any]] = []
    for row in rows:
        money = row["money"]
        if not money:
            continue
        if any(line["role"] == "forwarder" for line in money):
            via.append(row)
        elif any(line["role"] == "carrier" for line in money):
            direct.append(row)
    via_forwarder = sum(_role_profit(row, "forwarder") for row in via)
    via_carrier = sum(_role_profit(row, "carrier") for row in via)
    shares = _profit_shares(via_forwarder, via_carrier)
    carrier_loss_trips = sum(1 for row in via if _role_profit(row, "carrier") < 0)
    profits = [float(_role_profit(row, "carrier")) for row in direct]
    rate_pct = [pct for row in direct if (pct := _direct_rate_pct(row)) is not None]

    def phases(selected: list[dict[str, Any]]) -> tuple[int, int]:
        completed = sum(1 for row in selected if row.get("phase") == "completed")
        return completed, len(selected) - completed

    via_done, via_live = phases(via)
    direct_done, direct_live = phases(direct)
    return {
        "via": {
            "trips": len(via),
            "completed": via_done,
            "active": via_live,
            "split_n": len(via) if shares is not None else 0,
            "forwarder_profit_rub": via_forwarder,
            "carrier_profit_rub": via_carrier,
            "carrier_loss_trips": carrier_loss_trips,
            "forwarder_share_pct": None if shares is None else shares[0],
            "carrier_share_pct": None if shares is None else shares[1],
        },
        "direct": {
            "trips": len(direct),
            "completed": direct_done,
            "active": direct_live,
            "avg_profit_rub": _mean(profits),
            "avg_profit_pct": _mean(rate_pct),
            "rate_n": len(rate_pct),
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
        empty = plan.origin_city != cargo.origin and now < plan.arrive_pickup
        phase = _trip_phase(status, now, plan.depart_at)
        rows.append(
            {
                "truck_id": plan.truck_id,
                "company_id": company_id,
                "cargo_id": cargo_id,
                "origin": cargo.origin,
                "dest": cargo.dest,
                "empty": empty,
                "status": status,
                "phase": phase,
                "stage": _trip_stage(status, phase, empty, now, plan.load_start),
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
                "round_trip": sim.round_trip_money(cargo_id),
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


# Этапы рейса по ходу жизни: так их рисует полоса статистики и подписывают таблицы.
TRIP_STAGES = ("not_departed", "deadhead", "to_pickup", "waits_load", "loading", "loaded", "unloading", "delivered")


def _trip_stage(status: str, phase: str, empty: bool, now: datetime, load_start: datetime) -> str:
    """Что с машиной сейчас. Статус loading начинается с приезда в город погрузки, а погрузка — с окна груза."""
    if status == "delivered":
        return "delivered"
    if status == "unloading":
        return "unloading"
    if status == "loading":
        return "waits_load" if now < load_start else "loading"
    if status == "in_transit":
        return "loaded"
    if phase == "waiting":
        return "not_departed"
    return "deadhead" if empty else "to_pickup"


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
