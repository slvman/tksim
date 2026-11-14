"""Данные для страницы «Маржа»: живые числа прогона, по которым считаются маржа экспедитора и порог ТК.

Страница сама ничего не решает за агентов: она повторяет формулы ``tksim.agents.rules`` и лестницы
в ``static/margin-model.js`` и рисует их во времени. Здесь — только входы этих формул: города,
километры сценария, средние ATI и разброс по направлениям, ₽/км и параметры компаний, рабочий день.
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
                "spread_rub_per_km": quote.spread_rub_per_km,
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
            "start_delta": ladder.START_DELTA,
            "ceiling_delta": scenario.cargo.unclaimed_raise_max_group_pct / 100,
            "carrier_ceiling_delta": scenario.cargo.unclaimed_raise_max_carrier_pct / 100,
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
        },
        "mean_spread_rub_per_km": sim._mean_spread,
        "cities": [{"code": city.sim_code, "name": city.name} for city in scenario.cities],
        "lanes": lanes,
        "companies": [_company(company) for company in scenario.companies],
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
    }
