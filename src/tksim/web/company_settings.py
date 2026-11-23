"""Настройки одной компании: оверлей JSON поверх сценария.

Файл ``company_settings.json`` лежит рядом со сценарием и в git не входит.
``load_scenario`` его не читает. В файле только те компании, которые уже правили.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from tksim.algorithm import PARAM_SPECS, AlgoParams, AlgorithmError, parse_params
from tksim.scenario import (
    TUNING_FIELDS,
    CarrierTuning,
    Scenario,
    truck_specs,
    with_company_algorithm,
    with_company_tuning,
)
from tksim.web.settings import SettingsError

_FORBIDDEN = (
    "home_min_profit_pct",
    "return_min_profit_pct",
    "round_min_profit_pct",
    "instant_accept_profit_pct",
)

_FORWARDER_FIELDS = (
    "home",
    "fixed_cost_rub_per_month",
    "max_open_trips",
    "margin_pct",
    "margin_floor_pct",
    "margin_lift_max_pct",
    "margin_cut_after_min",
    "margin_cut_points",
    "next_round_hours",
    "fanout_local",
    "fanout_panda",
    "cancel_rating_penalty",
    "delivery_rating_increment",
    "forwarder_collect_min",
    "forwarder_collect_floor_real_s",
    "forwarder_deal_wait_min",
    "forwarder_deal_wait_floor_real_s",
    "carrier_offer_window_min",
    "carrier_offer_window_max",
    "carrier_stall_max_min",
    "carrier_stall_floor_real_s",
)
# Остальные «Параметры ТК» схемы: те же числа, что в панели на странице алгоритма.
SCHEME_FIELDS = tuple(spec.key for spec in PARAM_SPECS if spec.key not in TUNING_FIELDS)
_CARRIER_FIELDS = (
    *_FORWARDER_FIELDS,
    "cost_rub_per_km",
    "empty_cost_rub_per_km",
    "second_leg_profit_lift_pct",
    "rate_refresh_hours",
    "fleet_size",
    *TUNING_FIELDS,
    *SCHEME_FIELDS,
)
# Подписи — те же, что у чисел схемы. Новых имён у порога нет.
_TUNING_LABEL = {spec.key: spec.label for spec in PARAM_SPECS}


@dataclass(frozen=True, slots=True)
class CompanyPatch:
    home: str
    fixed_cost_rub_per_month: int
    max_open_trips: int
    margin_pct: float
    margin_floor_pct: float
    margin_lift_max_pct: float
    margin_cut_after_min: int
    margin_cut_points: float
    next_round_hours: int
    fanout_local: int
    fanout_panda: int
    cancel_rating_penalty: float
    delivery_rating_increment: float
    forwarder_collect_min: int
    forwarder_collect_floor_real_s: int
    forwarder_deal_wait_min: int
    forwarder_deal_wait_floor_real_s: int
    carrier_offer_window_min: int
    carrier_offer_window_max: int
    carrier_stall_max_min: int
    carrier_stall_floor_real_s: int
    cost_rub_per_km: float | None
    empty_cost_rub_per_km: float | None
    second_leg_profit_lift_pct: float | None
    # Час, после которого созревшая сделка сначала запрашивает ставку. У экспедитора нет.
    rate_refresh_hours: float | None
    fleet_size: int | None
    # Пять чисел порога котировки. У экспедитора нет.
    tuning: CarrierTuning | None = None
    # Все «Параметры ТК» схемы этой ТК; пять чисел порога в них те же, что в ``tuning``. У экспедитора нет.
    params: AlgoParams | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "home": self.home,
            "fixed_cost_rub_per_month": self.fixed_cost_rub_per_month,
            "max_open_trips": self.max_open_trips,
            "margin_pct": self.margin_pct,
            "margin_floor_pct": self.margin_floor_pct,
            "margin_lift_max_pct": self.margin_lift_max_pct,
            "margin_cut_after_min": self.margin_cut_after_min,
            "margin_cut_points": self.margin_cut_points,
            "next_round_hours": self.next_round_hours,
            "fanout_local": self.fanout_local,
            "fanout_panda": self.fanout_panda,
            "cancel_rating_penalty": self.cancel_rating_penalty,
            "delivery_rating_increment": self.delivery_rating_increment,
            "forwarder_collect_min": self.forwarder_collect_min,
            "forwarder_collect_floor_real_s": self.forwarder_collect_floor_real_s,
            "forwarder_deal_wait_min": self.forwarder_deal_wait_min,
            "forwarder_deal_wait_floor_real_s": self.forwarder_deal_wait_floor_real_s,
            "carrier_offer_window_min": self.carrier_offer_window_min,
            "carrier_offer_window_max": self.carrier_offer_window_max,
            "carrier_stall_max_min": self.carrier_stall_max_min,
            "carrier_stall_floor_real_s": self.carrier_stall_floor_real_s,
        }
        if self.cost_rub_per_km is not None:
            payload["cost_rub_per_km"] = self.cost_rub_per_km
        if self.empty_cost_rub_per_km is not None:
            payload["empty_cost_rub_per_km"] = self.empty_cost_rub_per_km
        if self.second_leg_profit_lift_pct is not None:
            payload["second_leg_profit_lift_pct"] = self.second_leg_profit_lift_pct
        if self.rate_refresh_hours is not None:
            payload["rate_refresh_hours"] = self.rate_refresh_hours
        if self.fleet_size is not None:
            payload["fleet_size"] = self.fleet_size
        if self.tuning is not None:
            payload.update(self.tuning.as_dict())
        if self.params is not None:
            numbers = self.params.to_dict()
            payload.update({key: numbers[key] for key in SCHEME_FIELDS})
        return payload


def company_settings_path() -> Path:
    from tksim.resources import runtime_dir

    return runtime_dir() / "company_settings.json"


def patch_from_company(scenario: Scenario, company_id: str) -> CompanyPatch:
    company = scenario.find_company(company_id)
    policy = company.policy
    return CompanyPatch(
        home=company.home_city,
        fixed_cost_rub_per_month=company.fixed_cost_rub_per_month,
        max_open_trips=policy.max_open_trips,
        margin_pct=policy.margin_pct,
        margin_floor_pct=policy.margin_floor_pct,
        margin_lift_max_pct=policy.margin_lift_max_pct,
        margin_cut_after_min=policy.margin_cut_after_min,
        margin_cut_points=policy.margin_cut_points,
        next_round_hours=policy.next_round_hours,
        fanout_local=policy.fanout_local,
        fanout_panda=policy.fanout_panda,
        cancel_rating_penalty=policy.cancel_rating_penalty,
        delivery_rating_increment=policy.delivery_rating_increment,
        forwarder_collect_min=policy.forwarder_collect_min,
        forwarder_collect_floor_real_s=policy.forwarder_collect_floor_real_s,
        forwarder_deal_wait_min=policy.forwarder_deal_wait_min,
        forwarder_deal_wait_floor_real_s=policy.forwarder_deal_wait_floor_real_s,
        carrier_offer_window_min=policy.carrier_offer_window_min,
        carrier_offer_window_max=policy.carrier_offer_window_max,
        carrier_stall_max_min=policy.carrier_stall_max_min,
        carrier_stall_floor_real_s=policy.carrier_stall_floor_real_s,
        cost_rub_per_km=company.cost_rub_per_km,
        empty_cost_rub_per_km=company.empty_cost_rub_per_km,
        second_leg_profit_lift_pct=company.second_leg_profit_lift_pct,
        rate_refresh_hours=None
        if company.kind != "carrier"
        else 1.0
        if company.rate_refresh_hours is None
        else company.rate_refresh_hours,
        fleet_size=None if company.kind != "carrier" else company.fleet_size,
        tuning=None if company.kind != "carrier" else company.tuning,
        params=None if company.kind != "carrier" else _with_tuning(company.flow.params, company.tuning),
    )


def parse_company_patch(payload: Any, *, kind: str, cities: set[str]) -> CompanyPatch:
    if not isinstance(payload, dict):
        raise SettingsError("Ожидается объект JSON")
    data = cast(dict[str, Any], payload)
    forbidden = [key for key in _FORBIDDEN if key in data]
    if forbidden:
        raise SettingsError("Пороги прибыли не читаются и на страницу не вынесены")
    allowed = set(_CARRIER_FIELDS if kind == "carrier" else _FORWARDER_FIELDS)
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise SettingsError(f"Неизвестное поле: {unknown[0]}")
    missing = [key for key in allowed if key not in data]
    if missing:
        raise SettingsError(f"Нет поля «{missing[0]}»")
    if kind != "carrier" and (
        "cost_rub_per_km" in data
        or "empty_cost_rub_per_km" in data
        or "second_leg_profit_lift_pct" in data
        or "rate_refresh_hours" in data
        or "fleet_size" in data
    ):
        raise SettingsError("У экспедитора нет себестоимости рейса и парка")
    home = data["home"]
    if not isinstance(home, str) or home not in cities:
        raise SettingsError("Домашний город: нет такого города в сценарии")
    window_min = _int(data["carrier_offer_window_min"], "Окно ожидания лучшего / «в круг», от", minimum=0)
    window_max = _int(data["carrier_offer_window_max"], "Окно ожидания лучшего / «в круг», до", minimum=0)
    if window_min > window_max:
        raise SettingsError("Окно ожидания лучшего / «в круг»: минимум больше максимума")
    tuning = None if kind != "carrier" else _tuning(data)
    return CompanyPatch(
        home=home,
        fixed_cost_rub_per_month=_int(data["fixed_cost_rub_per_month"], "Фиксированные расходы", minimum=0),
        max_open_trips=_int(data["max_open_trips"], "Незавершённых рейсов", minimum=1),
        margin_pct=_float(data["margin_pct"], "Маржа"),
        margin_floor_pct=_float(data["margin_floor_pct"], "Пол маржи"),
        margin_lift_max_pct=_float(data["margin_lift_max_pct"], "Подъём маржи"),
        margin_cut_after_min=_int(data["margin_cut_after_min"], "Снижать маржу через", minimum=0),
        margin_cut_points=_float(data["margin_cut_points"], "Снижение маржи"),
        next_round_hours=_int(data["next_round_hours"], "Пауза до раунда", minimum=1),
        fanout_local=_int(data["fanout_local"], "ТК в очереди раунда", minimum=0),
        fanout_panda=_int(data["fanout_panda"], "Ширина рассылки Panda", minimum=0),
        cancel_rating_penalty=_float(data["cancel_rating_penalty"], "Штраф рейтинга за отмену"),
        delivery_rating_increment=_float(data["delivery_rating_increment"], "Приращение рейтинга за доставку"),
        forwarder_collect_min=_int(data["forwarder_collect_min"], "Окно сбора ответов", minimum=0),
        forwarder_collect_floor_real_s=_int(
            data["forwarder_collect_floor_real_s"],
            "Пол окна сбора",
            minimum=0,
        ),
        forwarder_deal_wait_min=_int(data["forwarder_deal_wait_min"], "Ожидание подтверждения", minimum=0),
        forwarder_deal_wait_floor_real_s=_int(
            data["forwarder_deal_wait_floor_real_s"],
            "Пол ожидания",
            minimum=0,
        ),
        carrier_offer_window_min=window_min,
        carrier_offer_window_max=window_max,
        carrier_stall_max_min=_int(data["carrier_stall_max_min"], "Пауза ради выгодного / «в круг»", minimum=0),
        carrier_stall_floor_real_s=_int(data["carrier_stall_floor_real_s"], "Пол паузы ради выгодного", minimum=0),
        cost_rub_per_km=None
        if kind != "carrier"
        else _float(data["cost_rub_per_km"], "Себестоимость гружёного рейса, ₽/км", positive=True),
        empty_cost_rub_per_km=None
        if kind != "carrier"
        else _float(data["empty_cost_rub_per_km"], "Себестоимость порожнего пробега, ₽/км"),
        second_leg_profit_lift_pct=None
        if kind != "carrier"
        else _float(data["second_leg_profit_lift_pct"], "Прибавка второго плеча, %"),
        rate_refresh_hours=None
        if kind != "carrier"
        else _float(data["rate_refresh_hours"], "Опрос перед сделкой"),
        fleet_size=None if kind != "carrier" else _int(data["fleet_size"], "Машин в парке", minimum=1),
        tuning=tuning,
        params=None if tuning is None else _scheme_params(data, tuning),
    )


def copy_settings_patch(source: CompanyPatch, target: CompanyPatch) -> CompanyPatch:
    """Настройки источника для текущей компании той же роли.

    Имени в патче нет. У ТК число машин остаётся у текущей: парк и его история не переезжают.
    У экспедитора парка нет — переносятся только его настройки.
    """
    source_carrier = source.fleet_size is not None
    target_carrier = target.fleet_size is not None
    if source_carrier != target_carrier or (source.tuning is None) != (target.tuning is None):
        raise SettingsError("Скопировать настройки можно только между компаниями одной роли")
    if source_carrier:
        return replace(source, fleet_size=target.fleet_size)
    return source


def apply_company_patch(scenario: Scenario, company_id: str, patch: CompanyPatch) -> Scenario:
    """Новый сценарий: политика этой компании и список машин. Чужие компании не меняются.

    ``open_dialogs_max`` и ``start_trucks`` остаются как были: это настройки системы.
    """
    try:
        current = scenario.find_company(company_id)
    except KeyError as exc:
        raise SettingsError("Нет такой компании") from exc
    if current.kind == "carrier" and (
        patch.cost_rub_per_km is None
        or patch.empty_cost_rub_per_km is None
        or patch.second_leg_profit_lift_pct is None
        or patch.rate_refresh_hours is None
        or patch.fleet_size is None
        or patch.tuning is None
    ):
        raise SettingsError(
            "У ТК нужны себестоимость гружёного и порожнего пробега, прибавка второго плеча, "
            "час опроса перед сделкой, число машин и порог"
        )
    if current.kind != "carrier" and (
        patch.cost_rub_per_km is not None
        or patch.empty_cost_rub_per_km is not None
        or patch.second_leg_profit_lift_pct is not None
        or patch.rate_refresh_hours is not None
        or patch.fleet_size is not None
        or patch.tuning is not None
    ):
        raise SettingsError("У экспедитора нет себестоимости рейса, парка и порога котировки")
    city = scenario.city(patch.home)
    companies = []
    for company in scenario.companies:
        if company.company_id != company_id:
            companies.append(company)
            continue
        policy = replace(
            company.policy,
            margin_pct=patch.margin_pct,
            margin_floor_pct=patch.margin_floor_pct,
            margin_lift_max_pct=patch.margin_lift_max_pct,
            margin_cut_after_min=patch.margin_cut_after_min,
            margin_cut_points=patch.margin_cut_points,
            next_round_hours=patch.next_round_hours,
            fanout_local=patch.fanout_local,
            fanout_panda=patch.fanout_panda,
            cancel_rating_penalty=patch.cancel_rating_penalty,
            delivery_rating_increment=patch.delivery_rating_increment,
            forwarder_collect_min=patch.forwarder_collect_min,
            forwarder_collect_floor_real_s=patch.forwarder_collect_floor_real_s,
            forwarder_deal_wait_min=patch.forwarder_deal_wait_min,
            forwarder_deal_wait_floor_real_s=patch.forwarder_deal_wait_floor_real_s,
            carrier_offer_window_min=patch.carrier_offer_window_min,
            carrier_offer_window_max=patch.carrier_offer_window_max,
            carrier_stall_max_min=patch.carrier_stall_max_min,
            carrier_stall_floor_real_s=patch.carrier_stall_floor_real_s,
            max_open_trips=patch.max_open_trips,
        )
        companies.append(
            replace(
                company,
                home_city=city.sim_code,
                home_city_id=city.city_id,
                policy=policy,
                fixed_cost_rub_per_month=patch.fixed_cost_rub_per_month,
                cost_rub_per_km=company.cost_rub_per_km if company.kind != "carrier" else patch.cost_rub_per_km,
                empty_cost_rub_per_km=company.empty_cost_rub_per_km
                if company.kind != "carrier"
                else patch.empty_cost_rub_per_km,
                second_leg_profit_lift_pct=company.second_leg_profit_lift_pct
                if company.kind != "carrier"
                else patch.second_leg_profit_lift_pct,
                rate_refresh_hours=company.rate_refresh_hours
                if company.kind != "carrier"
                else patch.rate_refresh_hours,
                fleet_size=0 if company.kind != "carrier" else int(patch.fleet_size or 0),
            )
        )
    companies_t = tuple(companies)
    sample = scenario.trucks[0]
    trucks = truck_specs(
        companies_t,
        capacity_t=sample.capacity_t,
        volume_m3=sample.volume_m3,
        body_type=sample.body_type,
    )
    updated = replace(scenario, companies=companies_t, trucks=trucks)
    if current.kind == "carrier" and patch.tuning is not None:
        # Те же пять чисел — в прогоне и в схеме этой ТК. Узлы схемы не подменяются.
        updated = with_company_tuning(updated, company_id, patch.tuning)
        if patch.params is not None:
            # Остальные параметры ТК — тоже в схему: прогон читает их из неё.
            flow = updated.find_company(company_id).flow
            params = _with_tuning(patch.params, patch.tuning)
            updated = with_company_algorithm(updated, company_id, replace(flow, params=params))
    return updated


def overlay_notes(path: Path) -> list[str]:
    """Что в сохранённых настройках компаний расходится со встроенным поведением, словами для человека.

    Сейчас одно: «Прибавка второго плеча» больше нуля. Во встроенных настройках её нет — второе
    плечо проверяется сравнением с альтернативами; сохранённый процент действует сверх этого.
    Файл чтение не меняет: строка появляется при каждом старте, пока в нём стоит процент.
    """
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    if not isinstance(raw, dict):
        return []
    notes: list[str] = []
    for company_id, payload in raw.items():
        lift = payload.get("second_leg_profit_lift_pct") if isinstance(payload, dict) else None
        if isinstance(lift, (int, float)) and not isinstance(lift, bool) and lift > 0:
            notes.append(
                f"Настройки {company_id}: сохранена «Прибавка второго плеча» {float(lift):g} %. Во встроенных "
                "настройках её больше нет: второе плечо берётся, если оно не хуже альтернатив — остаться ждать "
                "другой груз или уехать порожняком. Сохранённый процент действует сверх этого как дополнительное "
                "ограничение. Убрать его — поставить 0 на странице компании."
            )
    return notes


def load_company_overlay(scenario: Scenario, path: Path) -> Scenario:
    if not path.is_file():
        return scenario
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SettingsError("Файл настроек компаний повреждён") from exc
    if not isinstance(raw, dict):
        raise SettingsError("Файл настроек компаний повреждён")
    cities = {city.sim_code for city in scenario.cities}
    for company_id, payload in raw.items():
        if not isinstance(company_id, str):
            raise SettingsError("Файл настроек компаний повреждён")
        try:
            company = scenario.find_company(company_id)
        except KeyError as exc:
            raise SettingsError(f"В файле настроек нет такой компании: {company_id}") from exc
        # Старые оверлеи не содержат приращение: сохраняем значение из сценария.
        if isinstance(payload, dict):
            payload = {"delivery_rating_increment": company.policy.delivery_rating_increment, **payload}
        # Старый оверлей без порожнего ₽/км: подставить значение сценария этой ТК.
        if (
            company.kind == "carrier"
            and isinstance(payload, dict)
            and "empty_cost_rub_per_km" not in payload
            and company.empty_cost_rub_per_km is not None
        ):
            payload = {**cast(dict[str, Any], payload), "empty_cost_rub_per_km": company.empty_cost_rub_per_km}
        # Старый оверлей без прибавки второго плеча: подставить значение сценария этой ТК.
        if (
            company.kind == "carrier"
            and isinstance(payload, dict)
            and "second_leg_profit_lift_pct" not in payload
            and company.second_leg_profit_lift_pct is not None
        ):
            payload = {
                **cast(dict[str, Any], payload),
                "second_leg_profit_lift_pct": company.second_leg_profit_lift_pct,
            }
        # Старый оверлей без часа опроса: оставить час, который у компании уже есть. Пустое поле сюда не попадает.
        if company.kind == "carrier" and isinstance(payload, dict) and "rate_refresh_hours" not in payload:
            hours = company.rate_refresh_hours
            payload = {
                **cast(dict[str, Any], payload),
                "rate_refresh_hours": 1.0 if hours is None else hours,
            }
        # Старый оверлей без пяти чисел порога: оставить порог, который у компании уже есть.
        if company.kind == "carrier" and isinstance(payload, dict) and any(key not in payload for key in TUNING_FIELDS):
            payload = {**company.tuning.as_dict(), **cast(dict[str, Any], payload)}
        # Старый оверлей без остальных параметров ТК: оставить те, что у компании уже есть.
        if company.kind == "carrier" and isinstance(payload, dict) and any(key not in payload for key in SCHEME_FIELDS):
            numbers = company.flow.params.to_dict()
            payload = {**{key: numbers[key] for key in SCHEME_FIELDS}, **cast(dict[str, Any], payload)}
        patch = parse_company_patch(payload, kind=company.kind, cities=cities)
        scenario = apply_company_patch(scenario, company_id, patch)
    return scenario


def write_company_patch(path: Path, company_id: str, patch: CompanyPatch) -> None:
    current: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SettingsError("Файл настроек компаний повреждён") from exc
        if not isinstance(loaded, dict):
            raise SettingsError("Файл настроек компаний повреждён")
        current = cast(dict[str, Any], loaded)
    current[company_id] = patch.to_dict()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(current, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _int(value: Any, label: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise SettingsError(f"{label}: нужно целое число ≥ {minimum}")
    return value


def _tuning(data: dict[str, Any]) -> CarrierTuning:
    """Пять чисел как в схеме: границы не подставляются, пустое не становится нулём или константой."""
    return CarrierTuning(**{key: _unbounded(data[key], _TUNING_LABEL[key]) for key in TUNING_FIELDS})


def _with_tuning(params: AlgoParams, tuning: CarrierTuning) -> AlgoParams:
    numbers: dict[str, Any] = dict(tuning.as_dict())
    return replace(params, **numbers)


def _scheme_params(data: dict[str, Any], tuning: CarrierTuning) -> AlgoParams:
    """Параметры ТК проверяются так же, как при сохранении схемы."""
    try:
        return parse_params({**{key: data[key] for key in SCHEME_FIELDS}, **tuning.as_dict()})
    except AlgorithmError as exc:
        raise SettingsError(str(exc)) from exc


def _unbounded(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError(f"{label}: нужно число")
    number = float(value)
    if not math.isfinite(number):
        raise SettingsError(f"{label}: нужно число")
    return number


def _float(value: Any, label: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError(f"{label}: нужно число ≥ 0")
    number = float(value)
    if not math.isfinite(number):
        raise SettingsError(f"{label}: нужно конечное число")
    if positive:
        if number <= 0:
            raise SettingsError(f"{label}: нужно число больше 0")
    elif number < 0:
        raise SettingsError(f"{label}: нужно число ≥ 0")
    return number
