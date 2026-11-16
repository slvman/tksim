"""Загрузка ``scenario.toml``. Файл — источник мира фазы 0."""

from __future__ import annotations

import hashlib
import math
import tomllib
from dataclasses import dataclass, field, replace
from datetime import datetime, time
from pathlib import Path
from typing import Any, cast

from tksim.algorithm import DEFAULT_ALGORITHM, Algorithm
from tksim.cargo.ladder import (
    DEFAULT_UNCLAIMED_RAISE_MAX_CARRIER_PCT,
    DEFAULT_UNCLAIMED_RAISE_MAX_GROUP_PCT,
    DEFAULT_UNCLAIMED_RAISE_PCT,
)
from tksim.forwarder_algorithm import DEFAULT_ALGORITHM as DEFAULT_FORWARDER_ALGORITHM
from tksim.forwarder_algorithm import ForwarderAlgorithm
from tksim.resources import resource_path
from tksim.world.clock import SPEED_PRESETS, ensure_msk
from tksim.world.movement import DEFAULT_TRUCK_SPEED_KMH, clock_seconds, day_length_seconds, in_work

START_TRUCKS = ("random", "home")


class ScenarioError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class City:
    sim_code: str
    city_id: int
    name: str
    lat: float
    lon: float
    demand_weight: float
    timezone: str
    name_in: str = ""


@dataclass(frozen=True, slots=True)
class Lane:
    origin: str
    dest: str
    km: int
    source: str


@dataclass(frozen=True, slots=True)
class Policy:
    margin_pct: float
    margin_floor_pct: float
    margin_lift_max_pct: float
    fanout_local: int
    fanout_panda: int
    forwarder_collect_min: int
    carrier_offer_window_min: int
    carrier_offer_window_max: int
    open_dialogs_max: int
    forwarder_collect_floor_real_s: int
    margin_cut_after_min: int
    margin_cut_points: float
    next_round_hours: int
    forwarder_deal_wait_min: int = 20
    forwarder_deal_wait_floor_real_s: int = 10
    carrier_stall_max_min: int = 40
    carrier_stall_floor_real_s: int = 20
    # Сколько «готовых» отнимает одна отмена предварительной сделки в формуле _score.
    cancel_rating_penalty: float = 1.0
    # Прибавка к рейтингу контрагента за каждую завершённую перевозку между фирмами.
    delivery_rating_increment: float = 1.0
    start_trucks: str = "random"
    max_open_trips: int = 2


# Имена полей — контракт JSON дневного агента. Значения по умолчанию совпадают с прежней формулой.
TUNING_FIELDS = (
    "home_direction_margin",
    "idle_margin_discount",
    "chain_surcharge",
    "round_trip_margin_pct",
    "concession_step",
)


@dataclass(frozen=True, slots=True)
class CarrierTuning:
    """Пять параметров порога ТК. Хранятся как есть: min/max на них нет.

    По умолчанию это прежние константы: домой 4, пункт за 3 часа простоя, 3 пункта за рейс
    не домой, круг строго выше 5 %, уступки нет.
    """

    home_direction_margin: float = 4.0
    idle_margin_discount: float = 1.0
    chain_surcharge: float = 3.0
    round_trip_margin_pct: float = 5.0
    concession_step: float = 0.0

    def as_dict(self) -> dict[str, float]:
        return {key: float(getattr(self, key)) for key in TUNING_FIELDS}


@dataclass(frozen=True, slots=True)
class Company:
    company_id: str
    kind: str
    name: str
    color: str
    home_city: str
    home_city_id: int
    ati_id: str
    cost_rub_per_km: float | None
    # Абсолютные ₽/км порожнего подгона этой ТК. У экспедитора нет.
    empty_cost_rub_per_km: float | None
    policy: Policy
    fixed_cost_rub_per_month: int = 0
    fleet_size: int = 0
    # На сколько процентов второе плечо обязано поднять прибыль круга. У экспедитора нет.
    second_leg_profit_lift_pct: float | None = None
    # Сколько часов опрос ставки остаётся свежим перед сделкой. У экспедитора нет.
    # None у ТК — тот же час, что значение по умолчанию: перед сделкой смотрим заново, если опрос старше.
    rate_refresh_hours: float | None = None
    tuning: CarrierTuning = field(default_factory=CarrierTuning)
    # Схема ответа экспедитору (запрос ставки, ставка, сделка) и числа формулы маржи. None — встроенная схема.
    algorithm: Algorithm | None = None

    # Схема экспедитора: раунды, очередь, сделка и ответы ТК. None — встроенная схема. У ТК нет.
    forwarder_algorithm: ForwarderAlgorithm | None = None

    @property
    def flow(self) -> Algorithm:
        return DEFAULT_ALGORITHM if self.algorithm is None else self.algorithm

    @property
    def forwarder_flow(self) -> ForwarderAlgorithm:
        return DEFAULT_FORWARDER_ALGORITHM if self.forwarder_algorithm is None else self.forwarder_algorithm


@dataclass(frozen=True, slots=True)
class TruckSpec:
    truck_id: str
    company_id: str
    label: str
    capacity_t: int
    volume_m3: int
    body_type: str
    home_city: str
    home_city_id: int


@dataclass(frozen=True, slots=True)
class CargoParams:
    carrier_per_day: float
    forwarder_per_day: float
    weight_t: float
    volume_m3: int
    shared_min: int
    shared_max: int
    expire_days: int
    shared_per_day: float
    ladder_step_hours: int = 1
    # 5 — прежний розыгрыш шага. 20 — потолок прямого груза ТК, 40 — экспедитор и общий лот.
    unclaimed_raise_pct: float = DEFAULT_UNCLAIMED_RAISE_PCT
    unclaimed_raise_max_carrier_pct: float = DEFAULT_UNCLAIMED_RAISE_MAX_CARRIER_PCT
    unclaimed_raise_max_group_pct: float = DEFAULT_UNCLAIMED_RAISE_MAX_GROUP_PCT


@dataclass(frozen=True, slots=True)
class SpeedConfig:
    presets: frozenset[int]
    default_local: int
    default_panda: int
    local_only: frozenset[int]


@dataclass(frozen=True, slots=True)
class Flags:
    subcontract: bool
    reposition_empty: bool


_LANE_INDEX: dict[tuple[int, int], dict[tuple[str, str], Lane]] = {}


@dataclass(frozen=True, slots=True)
class Scenario:
    path: Path
    scenario_hash: str
    cities: tuple[City, ...]
    lanes: tuple[Lane, ...]
    companies: tuple[Company, ...]
    trucks: tuple[TruckSpec, ...]
    policy: Policy
    cargo: CargoParams
    speed: SpeedConfig
    flags: Flags
    clock_start: datetime
    tick_seconds: float
    day_start: time
    day_end: time
    dialog_cutoff_min: int
    speed_kmh: int
    # Рабочие часы стоянки на погрузке и отдельно столько же на выгрузке. 0 — мгновенно.
    load_unload_hours: float

    def city(self, sim_code: str) -> City:
        for city in self.cities:
            if city.sim_code == sim_code:
                return city
        raise KeyError(sim_code)

    def lane(self, origin: str, dest: str) -> Lane:
        key = (id(self), id(self.lanes))
        index = _LANE_INDEX.get(key)
        if index is None:
            index = {(lane.origin, lane.dest): lane for lane in self.lanes}
            _LANE_INDEX[key] = index
        try:
            return index[(origin, dest)]
        except KeyError:
            raise KeyError((origin, dest)) from None

    def find_company(self, company_id: str) -> Company:
        for company in self.companies:
            if company.company_id == company_id:
                return company
        raise KeyError(company_id)

    @property
    def day_seconds(self) -> int:
        return day_length_seconds(self.day_start, self.day_end)


def with_company_algorithm(scenario: Scenario, company_id: str, algorithm: Algorithm | None) -> Scenario:
    """Новый сценарий: у одной ТК другая схема ответа. Пять чисел порога в прогоне берутся из неё же."""
    found = False
    companies: list[Company] = []
    for company in scenario.companies:
        if company.company_id == company_id:
            flow = DEFAULT_ALGORITHM if algorithm is None else algorithm
            companies.append(
                replace(
                    company,
                    algorithm=None if flow == DEFAULT_ALGORITHM else flow,
                    tuning=CarrierTuning(**flow.params.tuning()),
                )
            )
            found = True
        else:
            companies.append(company)
    if not found:
        raise KeyError(company_id)
    return replace(scenario, companies=tuple(companies))


def with_forwarder_algorithm(scenario: Scenario, company_id: str, algorithm: ForwarderAlgorithm | None) -> Scenario:
    """Новый сценарий: у одного экспедитора другая схема переговоров. Остальные компании те же."""
    company = scenario.find_company(company_id)
    own = None if algorithm is None or algorithm == DEFAULT_FORWARDER_ALGORITHM else algorithm
    changed = replace(company, forwarder_algorithm=own)
    return replace(
        scenario,
        companies=tuple(changed if item.company_id == company_id else item for item in scenario.companies),
    )


def with_company_tuning(scenario: Scenario, company_id: str, tuning: CarrierTuning) -> Scenario:
    """Новый сценарий: у одной компании другие пять параметров. Остальные компании те же.

    Те же пять чисел записываются в схему компании: схема и прогон не расходятся.
    """
    company = scenario.find_company(company_id)
    numbers: dict[str, Any] = dict(tuning.as_dict())
    flow = replace(company.flow, params=replace(company.flow.params, **numbers))
    return with_company_algorithm(scenario, company_id, flow)


def scenario_path() -> Path:
    return resource_path("scenario.toml")


def load_scenario(path: Path | None = None) -> Scenario:
    source = path or scenario_path()
    raw_bytes = source.read_bytes()
    raw = tomllib.loads(raw_bytes.decode("utf-8"))
    cities = _cities(raw)
    by_code = {city.sim_code: city for city in cities}
    policy = _policy(raw)
    fleet = _fleet(raw)
    companies = _companies(raw, by_code, policy, per_carrier=int(fleet["per_carrier"]))
    trucks = _trucks(companies, fleet)
    cargo = _cargo(raw)
    if not 1 <= cargo.shared_min <= cargo.shared_max <= len(companies):
        raise ScenarioError("cargo.shared_min..shared_max must fit the number of companies")
    day_start = _hhmm(raw["day"]["start"], "day.start")
    day_end = _hhmm(raw["day"]["end"], "day.end")
    if clock_seconds(day_end) <= clock_seconds(day_start):
        raise ScenarioError("day.end must be after day.start")
    dialog_cutoff_min = _dialog_cutoff(raw, day_start, day_end)
    clock_start = _clock_start(raw)
    if not in_work(clock_start, day_start, day_end):
        raise ScenarioError("clock.start must fall inside the work day")
    return Scenario(
        path=source,
        scenario_hash=hashlib.sha256(raw_bytes).hexdigest(),
        cities=cities,
        lanes=_lanes(raw, by_code),
        companies=companies,
        trucks=trucks,
        policy=policy,
        cargo=cargo,
        speed=_speed(raw),
        flags=_flags(raw),
        clock_start=clock_start,
        tick_seconds=_tick_seconds(raw),
        day_start=day_start,
        day_end=day_end,
        dialog_cutoff_min=dialog_cutoff_min,
        speed_kmh=_speed_kmh(raw),
        load_unload_hours=_non_negative_float(raw["movement"]["load_unload_hours"], "movement.load_unload_hours"),
    )


def _cities(raw: dict[str, Any]) -> tuple[City, ...]:
    rows = raw.get("city")
    if not isinstance(rows, list) or len(rows) != 9:
        raise ScenarioError("scenario needs exactly 9 cities")
    cities: list[City] = []
    seen_codes: set[str] = set()
    seen_ids: set[int] = set()
    for row in rows:
        code = _text(row, "sim_code")
        city_id = _positive_int(row["city_id"], f"{code}.city_id")
        if code in seen_codes or city_id in seen_ids:
            raise ScenarioError(f"duplicate city {code}")
        seen_codes.add(code)
        seen_ids.add(city_id)
        lat = float(row["lat"])
        lon = float(row["lon"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ScenarioError(f"coordinates out of range for {code}")
        weight = _positive_float(row["demand_weight"], f"{code}.demand_weight")
        if weight <= 0:
            raise ScenarioError(f"demand_weight must be positive for {code}")
        timezone = str(row.get("timezone") or "")
        cities.append(
            City(
                sim_code=code,
                city_id=city_id,
                name=_text(row, "name"),
                lat=lat,
                lon=lon,
                demand_weight=weight,
                timezone=timezone,
                name_in=str(row.get("name_in") or ""),
            )
        )
    return tuple(cities)


def _lanes(raw: dict[str, Any], cities: dict[str, City]) -> tuple[Lane, ...]:
    rows = raw.get("lane")
    if not isinstance(rows, list):
        raise ScenarioError("lanes are missing")
    directed: dict[tuple[str, str], Lane] = {}
    for row in rows:
        origin = _text(row, "from")
        dest = _text(row, "to")
        if origin == dest or origin not in cities or dest not in cities:
            raise ScenarioError(f"bad lane {origin}->{dest}")
        km = _positive_int(row["km"], f"lane {origin}->{dest}")
        source = _text(row, "source")
        if source not in {"scenario", "gis-rm"}:
            raise ScenarioError(f"unknown lane source {source}")
        # Каждая строка — одно направление. Обратное не копируется: километры могут различаться.
        pair = (origin, dest)
        lane = Lane(origin=origin, dest=dest, km=km, source=source)
        previous = directed.get(pair)
        if previous is not None and (previous.km != km or previous.source != source):
            raise ScenarioError(f"conflicting lane {origin}->{dest}")
        directed[pair] = lane
    for origin in cities:
        for dest in cities:
            if origin != dest and (origin, dest) not in directed:
                raise ScenarioError(f"missing lane {origin}->{dest}")
    return tuple(directed.values())


def _policy(raw: dict[str, Any]) -> Policy:
    row = raw["policy"]
    window_min = int(row["carrier_offer_window_min"])
    window_max = int(row["carrier_offer_window_max"])
    if window_min < 0 or window_max < window_min:
        raise ScenarioError("carrier offer window is invalid")
    defaults = Policy.__dataclass_fields__
    # Старые сценарии без этих ключей грузятся со значениями по умолчанию; hold_* больше не читаются.
    timeouts = {
        key: _optional_int(row, key, cast(int, defaults[key].default), minimum=minimum)
        for key, minimum in (
            ("forwarder_deal_wait_min", 1),
            ("forwarder_deal_wait_floor_real_s", 0),
            ("carrier_stall_max_min", 1),
            ("carrier_stall_floor_real_s", 0),
        )
    }
    start_trucks = row.get("start_trucks", defaults["start_trucks"].default)
    if start_trucks not in START_TRUCKS:
        raise ScenarioError('policy.start_trucks must be "random" or "home"')
    cancel_penalty = row.get("cancel_rating_penalty", defaults["cancel_rating_penalty"].default)
    delivery_increment = row.get("delivery_rating_increment", defaults["delivery_rating_increment"].default)
    return Policy(
        margin_pct=_non_negative_float(row["margin_pct"], "policy.margin_pct"),
        margin_floor_pct=_non_negative_float(row["margin_floor_pct"], "policy.margin_floor_pct"),
        margin_lift_max_pct=_non_negative_float(row["margin_lift_max_pct"], "policy.margin_lift_max_pct"),
        fanout_local=int(row["fanout_local"]),
        fanout_panda=int(row["fanout_panda"]),
        forwarder_collect_min=int(row["forwarder_collect_min"]),
        carrier_offer_window_min=window_min,
        carrier_offer_window_max=window_max,
        open_dialogs_max=int(row["open_dialogs_max"]),
        forwarder_collect_floor_real_s=int(row["forwarder_collect_floor_real_s"]),
        margin_cut_after_min=int(row["margin_cut_after_min"]),
        margin_cut_points=_non_negative_float(row["margin_cut_points"], "policy.margin_cut_points"),
        next_round_hours=int(row["next_round_hours"]),
        cancel_rating_penalty=_non_negative_float(cancel_penalty, "policy.cancel_rating_penalty"),
        delivery_rating_increment=_non_negative_float(delivery_increment, "policy.delivery_rating_increment"),
        start_trucks=start_trucks,
        **timeouts,
    )


def _optional_int(row: dict[str, Any], key: str, default: int, *, minimum: int) -> int:
    value = row.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ScenarioError(f"policy.{key} must be an integer >= {minimum}")
    return value


def _companies(
    raw: dict[str, Any],
    cities: dict[str, City],
    policy: Policy,
    *,
    per_carrier: int,
) -> tuple[Company, ...]:
    rows = raw.get("company")
    if not isinstance(rows, list) or len(rows) != 6:
        raise ScenarioError("scenario needs exactly 6 companies")
    kinds = [row.get("kind") for row in rows]
    if kinds.count("forwarder") != 3 or kinds.count("carrier") != 3:
        raise ScenarioError("scenario needs 3 forwarders and 3 carriers")
    companies: list[Company] = []
    seen: set[str] = set()
    for row in rows:
        company_id = _text(row, "id")
        if company_id in seen:
            raise ScenarioError(f"duplicate company {company_id}")
        seen.add(company_id)
        kind = _text(row, "kind")
        if kind not in {"forwarder", "carrier"}:
            raise ScenarioError(f"unknown kind for {company_id}")
        home = _text(row, "home")
        if home not in cities:
            raise ScenarioError(f"unknown home city for {company_id}")
        if "cost_factor" in row:
            raise ScenarioError(f"{company_id}.cost_factor is not used; set cost_rub_per_km on a carrier")
        if kind == "carrier":
            if "cost_rub_per_km" not in row:
                raise ScenarioError(f"{company_id}.cost_rub_per_km is missing")
            cost_rub_per_km = _positive_float(row["cost_rub_per_km"], f"{company_id}.cost_rub_per_km")
            if "empty_cost_rub_per_km" not in row:
                raise ScenarioError(f"{company_id}.empty_cost_rub_per_km is missing")
            empty_cost_rub_per_km = _non_negative_float(
                row["empty_cost_rub_per_km"], f"{company_id}.empty_cost_rub_per_km"
            )
            # Старый сценарий без поля: те же 20 %, что настройка ТК по умолчанию.
            if "second_leg_profit_lift_pct" in row:
                second_leg_profit_lift_pct = _non_negative_float(
                    row["second_leg_profit_lift_pct"], f"{company_id}.second_leg_profit_lift_pct"
                )
            else:
                second_leg_profit_lift_pct = 20.0
            # Старый сценарий без поля: час. Ноль допустим — перед сделкой ставка запрашивается всегда.
            if "rate_refresh_hours" in row:
                rate_refresh_hours = _non_negative_float(
                    row["rate_refresh_hours"], f"{company_id}.rate_refresh_hours"
                )
            else:
                rate_refresh_hours = 1.0
        else:
            if "cost_rub_per_km" in row:
                raise ScenarioError(f"{company_id} is a forwarder and has no cost_rub_per_km")
            if "empty_cost_rub_per_km" in row:
                raise ScenarioError(f"{company_id} is a forwarder and has no empty_cost_rub_per_km")
            if "second_leg_profit_lift_pct" in row:
                raise ScenarioError(f"{company_id} is a forwarder and has no second_leg_profit_lift_pct")
            if "rate_refresh_hours" in row:
                raise ScenarioError(f"{company_id} is a forwarder and has no rate_refresh_hours")
            cost_rub_per_km = None
            empty_cost_rub_per_km = None
            second_leg_profit_lift_pct = None
            rate_refresh_hours = None
        fixed_cost = _non_negative_int(
            row.get("fixed_cost_rub_per_month", 0),
            f"{company_id}.fixed_cost_rub_per_month",
        )
        companies.append(
            Company(
                company_id=company_id,
                kind=kind,
                name=_text(row, "name"),
                color=_text(row, "color"),
                home_city=home,
                home_city_id=cities[home].city_id,
                ati_id=str(row.get("ati_id") or ""),
                cost_rub_per_km=cost_rub_per_km,
                empty_cost_rub_per_km=empty_cost_rub_per_km,
                second_leg_profit_lift_pct=second_leg_profit_lift_pct,
                rate_refresh_hours=rate_refresh_hours,
                policy=policy,
                fixed_cost_rub_per_month=fixed_cost,
                fleet_size=per_carrier if kind == "carrier" else 0,
            )
        )
    return tuple(companies)


def _fleet(raw: dict[str, Any]) -> dict[str, Any]:
    fleet: dict[str, Any] = raw["fleet"]
    body = _text(fleet, "body_type")
    if body != "tent":
        raise ScenarioError("fleet body_type must be tent")
    capacity = int(fleet["capacity_t"])
    volume = int(fleet["volume_m3"])
    per_carrier = int(fleet["per_carrier"])
    if capacity != 20 or volume != 82 or per_carrier != 5:
        raise ScenarioError("fleet must be 5 tent trucks of 20 t / 82 m3 per carrier")
    return fleet


def truck_specs(
    companies: tuple[Company, ...],
    *,
    capacity_t: int,
    volume_m3: int,
    body_type: str,
) -> tuple[TruckSpec, ...]:
    trucks: list[TruckSpec] = []
    for company in companies:
        if company.kind != "carrier" or company.fleet_size <= 0:
            continue
        for index in range(1, company.fleet_size + 1):
            truck_id = f"{company.company_id}-{index}"
            trucks.append(
                TruckSpec(
                    truck_id=truck_id,
                    company_id=company.company_id,
                    label=truck_id,
                    capacity_t=capacity_t,
                    volume_m3=volume_m3,
                    body_type=body_type,
                    home_city=company.home_city,
                    home_city_id=company.home_city_id,
                )
            )
    return tuple(trucks)


def _trucks(companies: tuple[Company, ...], fleet: dict[str, Any]) -> tuple[TruckSpec, ...]:
    return truck_specs(
        companies,
        capacity_t=int(fleet["capacity_t"]),
        volume_m3=int(fleet["volume_m3"]),
        body_type=str(fleet["body_type"]),
    )


def _cargo(raw: dict[str, Any]) -> CargoParams:
    row = raw["cargo"]
    if "ladder_step_hours" in row:
        ladder_step_hours = _positive_int(row["ladder_step_hours"], "cargo.ladder_step_hours")
    else:
        ladder_step_hours = 1
    if "unclaimed_raise_pct" in row:
        unclaimed_raise_pct = _non_negative_float(row["unclaimed_raise_pct"], "cargo.unclaimed_raise_pct")
    else:
        unclaimed_raise_pct = DEFAULT_UNCLAIMED_RAISE_PCT
    if "unclaimed_raise_max_carrier_pct" in row:
        unclaimed_raise_max_carrier_pct = _non_negative_float(
            row["unclaimed_raise_max_carrier_pct"], "cargo.unclaimed_raise_max_carrier_pct"
        )
    else:
        unclaimed_raise_max_carrier_pct = DEFAULT_UNCLAIMED_RAISE_MAX_CARRIER_PCT
    if "unclaimed_raise_max_group_pct" in row:
        unclaimed_raise_max_group_pct = _non_negative_float(
            row["unclaimed_raise_max_group_pct"], "cargo.unclaimed_raise_max_group_pct"
        )
    else:
        unclaimed_raise_max_group_pct = DEFAULT_UNCLAIMED_RAISE_MAX_GROUP_PCT
    return CargoParams(
        carrier_per_day=_non_negative_float(row["carrier_per_day"], "cargo.carrier_per_day"),
        forwarder_per_day=_non_negative_float(row["forwarder_per_day"], "cargo.forwarder_per_day"),
        weight_t=_full_truck_weight(row["weight_t"]),
        volume_m3=_full_truck_volume(row["volume_m3"]),
        shared_min=int(row["shared_min"]),
        shared_max=int(row["shared_max"]),
        expire_days=int(row["expire_days"]),
        shared_per_day=_non_negative_float(row["shared_per_day"], "cargo.shared_per_day"),
        ladder_step_hours=ladder_step_hours,
        unclaimed_raise_pct=unclaimed_raise_pct,
        unclaimed_raise_max_carrier_pct=unclaimed_raise_max_carrier_pct,
        unclaimed_raise_max_group_pct=unclaimed_raise_max_group_pct,
    )


def _speed(raw: dict[str, Any]) -> SpeedConfig:
    row = raw["speed"]
    presets = frozenset(int(item) for item in row["presets"])
    local_only = frozenset(int(item) for item in row["local_only"])
    if presets != SPEED_PRESETS:
        raise ScenarioError("speed presets must be 60, 600, 1200, 2400, 3600")
    if not local_only <= presets:
        raise ScenarioError("local_only speed is outside presets")
    default_local = int(row["default_local"])
    default_panda = int(row["default_panda"])
    if default_local not in presets or default_panda not in presets:
        raise ScenarioError("default speed is outside presets")
    if default_panda in local_only:
        raise ScenarioError("panda default speed is local-only")
    return SpeedConfig(
        presets=presets,
        default_local=default_local,
        default_panda=default_panda,
        local_only=local_only,
    )


def _flags(raw: dict[str, Any]) -> Flags:
    row = raw["flags"]
    return Flags(
        subcontract=bool(row["subcontract"]),
        reposition_empty=bool(row["reposition_empty"]),
    )


def _dialog_cutoff(raw: dict[str, Any], day_start: time, day_end: time) -> int:
    value = raw["day"]["dialog_cutoff_min"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ScenarioError("day.dialog_cutoff_min must be a non-negative integer")
    if value * 60 >= day_length_seconds(day_start, day_end):
        raise ScenarioError("day.dialog_cutoff_min covers the whole work day")
    return value


def _clock_start(raw: dict[str, Any]) -> datetime:
    value = raw["clock"]["start"]
    try:
        parsed = datetime.fromisoformat(value)
        return ensure_msk(parsed)
    except (TypeError, ValueError) as exc:
        raise ScenarioError("clock.start must be MSK, +03:00") from exc


def _tick_seconds(raw: dict[str, Any]) -> float:
    tick_ms = int(raw["clock"]["tick_ms"])
    if tick_ms != 200:
        raise ScenarioError("clock tick must be 200 ms")
    return tick_ms / 1000


def _hhmm(value: str, label: str) -> time:
    try:
        hour, minute = value.split(":")
        parsed = time(int(hour), int(minute))
    except (AttributeError, ValueError) as exc:
        raise ScenarioError(f"{label} must be HH:MM") from exc
    if parsed.isoformat(timespec="minutes") != value:
        raise ScenarioError(f"{label} must be HH:MM")
    return parsed


def _text(row: dict[str, Any], key: str) -> str:
    value = row[key]
    if not isinstance(value, str) or not value.strip():
        raise ScenarioError(f"empty {key}")
    return value


def _full_truck_weight(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) != 20:
        raise ScenarioError("cargo.weight_t must be 20")
    return 20.0


def _full_truck_volume(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value != 82:
        raise ScenarioError("cargo.volume_m3 must be 82")
    return 82


def _non_negative_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ScenarioError(f"{label} must be an integer >= 0")
    return value


def _speed_kmh(raw: dict[str, Any]) -> int:
    """Нет ключа — 70 км/ч. Явное неположительное число отвергает сценарий."""
    row = raw["movement"]
    if "speed_kmh" not in row:
        return DEFAULT_TRUCK_SPEED_KMH
    return _positive_int(row["speed_kmh"], "movement.speed_kmh")


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ScenarioError(f"{label} must be a positive integer")
    return value


def _positive_float(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or float(value) <= 0:
        raise ScenarioError(f"{label} must be positive")
    return float(value)


def _non_negative_float(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or float(value) < 0:
        raise ScenarioError(f"{label} must be a number >= 0")
    return float(value)
