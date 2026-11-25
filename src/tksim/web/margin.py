"""Данные для страницы «Маржа»: живые числа прогона, по которым считаются маржа экспедитора и порог ТК.

Страница сама ничего не решает за агентов: она повторяет формулы ``tksim.agents.rules`` и лестницы
в ``static/margin-model.js`` и рисует их во времени. Здесь — только входы этих формул: города,
километры сценария, средние ATI и разброс по направлениям, веса направлений, ₽/км и параметры
компаний, рабочий день. У ТК вместе с пятью числами порога идут три числа схемы, по которым прогон
правит порог и круг: учёт ценности города, норма круга на машино-день и её снижение за простой.
Ценность городов — исключение: её страница берёт готовой из прогона.
"""

from __future__ import annotations

from typing import Any

from tksim.agents import rules
from tksim.cargo import ladder
from tksim.rates.quote import LADDER_TONNAGE_T
from tksim.rates.snapshot import rates_status
from tksim.scenario import Company
from tksim.sim.runner import WorldSim


def build_margin_model(sim: WorldSim) -> dict[str, Any]:
    scenario = sim.engine.scenario
    rates = rates_status(sim.provider)
    lanes: list[dict[str, Any]] = []
    for lane in scenario.lanes:
        origin = scenario.city(lane.origin)
        dest = scenario.city(lane.dest)
        quote = sim.provider.quote(
            from_city_id=origin.city_id,
            to_city_id=dest.city_id,
            body_type="tent",
            weight_t=LADDER_TONNAGE_T,
        )
        lanes.append(
            {
                "from": lane.origin,
                "to": lane.dest,
                "km": lane.km,
                "average_rub": quote.usable_average(),
                "ceiling_rub": quote.growth_ceiling_rub(
                    shared=False,
                    ceiling_markup_pct=scenario.cargo.solo_ceiling_markup_pct,
                ),
                "spread_rub_per_km": quote.spread_rub_per_km,
                "cargo_weight": sim.generator.directions.weight(lane.origin, lane.dest),
            }
        )
    return {
        "rates": rates["kind"],
        "rates_label": rates["label"],
        "clock": {
            "start": sim.engine.clock.start.isoformat(),
            "now": sim.engine.clock.now.isoformat(),
        },
        "day": {
            "start": scenario.day_start.strftime("%H:%M"),
            "end": scenario.day_end.strftime("%H:%M"),
            "dialog_cutoff_min": scenario.dialog_cutoff_min,
        },
        "movement": {
            "speed_kmh": scenario.speed_kmh,
            "load_unload_hours": scenario.load_unload_hours,
        },
        "cargo": {
            "ladder_step_hours": scenario.cargo.ladder_step_hours,
            "expire_days": scenario.cargo.expire_days,
        },
        "ladder": {
            "start_delta": scenario.cargo.solo_start_markup_pct / 100,
            "ceiling_markup_pct": scenario.cargo.solo_ceiling_markup_pct,
            "raise_pct": scenario.cargo.unclaimed_raise_pct,
            "p_zero": ladder.P_ZERO,
            "p_band": ladder.P_BAND,
            "band_min_pct": ladder.BAND_MIN_PCT,
            "band_max_pct": ladder.BAND_MAX_PCT,
            "fixed_step_pct": ladder.FIXED_STEP_PCT,
        },
        "constants": {
            "instant_margin_extra": rules.INSTANT_MARGIN_EXTRA,
            "direction_from_home": rules.direction_margin("a", "b", "a"),
            "direction_other": rules.direction_margin("a", "b", "c"),
            "idle_cap": rules.idle_relief(1e9, per_three_hours=1.0),
            "chain_cap": rules.chain_margin(10**6, per_trip=1.0),
            "margin_cap": rules.carrier_margin(direction=1e9, idle_hours=0, away_trips=0),
            "route_day_step": rules.ROUTE_DAY_STEP,
            "route_empty_step": rules.ROUTE_EMPTY_STEP,
        },
        "mean_spread_rub_per_km": sim._mean_spread,
        "cities": [{"code": city.sim_code, "name": city.name} for city in scenario.cities],
        "positions": _positions(sim),
        "lanes": lanes,
        "companies": [_company(company) for company in scenario.companies],
    }


def _positions(sim: WorldSim) -> dict[str, Any]:
    """Ценность городов прогона и входы, по которым она посчитана.

    Числа — прямо из ``WorldSim._position_table``: страница их не пересчитывает, чтобы не
    разойтись с прогоном. ``cities`` — поток грузов города и шанс найти груз, он у всех ТК
    один; ``carriers`` — ценность каждого города для этой ТК, её ₽/км, доля учёта ценности
    из схемы и ``rate_factor`` — какую долю средней ATI ТК ждёт получить за рейс: по ней, а не
    по самой средней, посчитаны числа. ``values`` — то, что ТК видит в решениях: у города, из которого нет ни одной
    средней ATI, оценки нет (``null``). ``estimates`` — числа самого пересчёта, они есть и у
    такого города: его слагаемые нужны, чтобы объяснить ценность соседей.
    """
    scenario = sim.engine.scenario
    codes = [city.sim_code for city in scenario.cities]
    outgoing = {code: 0 for code in codes}
    incoming = {code: 0 for code in codes}
    for (origin, dest), (weight, _average) in sim._lanes().items():
        if weight > 0:
            outgoing[origin] += weight
            incoming[dest] += weight
    cities = [
        {
            "code": code,
            "outgoing": outgoing[code],
            "incoming": incoming[code],
            "chance": 1.0 if incoming[code] <= 0 else min(1.0, outgoing[code] / incoming[code]),
        }
        for code in codes
    ]
    carriers = []
    for company in scenario.companies:
        if company.kind != "carrier":
            continue
        table, values = sim._position_table(company.company_id)
        carriers.append(
            {
                "id": company.company_id,
                "share_pct": company.flow.params.position_value_share_pct,
                "cost_rub_per_km": company.cost_rub_per_km,
                "empty_cost_rub_per_km": company.empty_cost_rub_per_km,
                "rate_factor": sim._rate_factor(company.company_id),
                "values": {code: values.get(code) for code in codes},
                "estimates": {code: table.values.get(code) for code in codes},
            }
        )
    return {
        "horizon": rules.POSITION_HORIZON,
        "rounds": rules.POSITION_ROUNDS,
        "weight_t": scenario.cargo.weight_t,
        "cities": cities,
        "carriers": carriers,
    }


def _company(company: Company) -> dict[str, Any]:
    policy = company.policy
    return {
        "id": company.company_id,
        "kind": company.kind,
        "name": company.name,
        "color": company.color,
        "home": company.home_city,
        "cost_rub_per_km": company.cost_rub_per_km,
        "empty_cost_rub_per_km": company.empty_cost_rub_per_km,
        "second_leg_profit_lift_pct": company.second_leg_profit_lift_pct,
        "fixed_cost_rub_per_month": company.fixed_cost_rub_per_month,
        "policy": {
            "margin_pct": policy.margin_pct,
            "margin_floor_pct": policy.margin_floor_pct,
            "margin_lift_max_pct": policy.margin_lift_max_pct,
            "margin_cut_after_min": policy.margin_cut_after_min,
            "margin_cut_points": policy.margin_cut_points,
            "next_round_hours": policy.next_round_hours,
            "forwarder_collect_min": policy.forwarder_collect_min,
            "forwarder_deal_wait_min": policy.forwarder_deal_wait_min,
            "carrier_offer_window_min": policy.carrier_offer_window_min,
            "carrier_offer_window_max": policy.carrier_offer_window_max,
            "carrier_stall_max_min": policy.carrier_stall_max_min,
            "max_open_trips": policy.max_open_trips,
        },
        "tuning": company.tuning.as_dict(),
        "params": _params(company),
    }


def _params(company: Company) -> dict[str, float] | None:
    """Числа схемы ТК, которые входят в порог и круг помимо пяти параметров: учёт ценности города,
    норма круга на машино-день и за сколько часов простоя она сходит в ноль. У экспедитора их нет."""
    if company.kind != "carrier":
        return None
    params = company.flow.params
    return {
        "position_value_share_pct": float(params.position_value_share_pct),
        "route_day_min": float(params.route_day_min),
        "route_day_wait_hours": float(params.route_day_wait_hours),
    }
