"""Настройки системы дашборда: оверлей JSON поверх ``scenario.toml``.

Файл ``system_settings.json`` лежит рядом со сценарием, в git не входит.
``load_scenario`` его не читает: без явного оверлея тесты видят только toml.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, replace
from datetime import time
from pathlib import Path
from typing import Any, cast

from tksim.agents.daily import (
    DEFAULT_EVERY_N_DAYS,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    DEFAULT_RETRIES,
    DEFAULT_TEMPERATURE,
    DEFAULT_TIMEOUT_S,
    DailyCallConfig,
)
from tksim.cargo.ladder import (
    DEFAULT_UNCLAIMED_RAISE_MAX_CARRIER_PCT,
    DEFAULT_UNCLAIMED_RAISE_MAX_GROUP_PCT,
    DEFAULT_UNCLAIMED_RAISE_PCT,
)
from tksim.resources import runtime_dir
from tksim.scenario import START_TRUCKS, Policy, Scenario
from tksim.world.movement import DEFAULT_TRUCK_SPEED_KMH

JOURNAL_QUERY_LIMIT = 80
JOURNAL_LIMIT = 100
JOURNAL_LIMIT_MAX = 500
JOURNAL_CAP = 2000
SIM_HOUR_SECONDS = 3600
# Старый empty_cost_factor был долей от ₽/км гружёного. Дефолт ТК1 — 75, поэтому 0,80 читается как 60 ₽/км.
_LEGACY_LOADED_RUB_PER_KM = 75.0


class SettingsError(ValueError):
    pass


class ModelBusy(Exception):
    """Идёт вызов модели: страницу настроек сейчас нельзя сохранить."""


@dataclass(frozen=True, slots=True)
class SystemSettings:
    day_start: str
    day_end: str
    dialog_cutoff_min: int
    default_local: int
    speed_kmh: int
    load_unload_hours: float
    empty_cost_rub_per_km: float
    open_dialogs_max: int
    carrier_per_day: float
    forwarder_per_day: float
    shared_per_day: float
    shared_min: int
    shared_max: int
    expire_days: int
    ladder_step_hours: int
    unclaimed_raise_pct: float
    unclaimed_raise_max_carrier_pct: float
    unclaimed_raise_max_group_pct: float
    journal_query_limit: int
    journal_limit_max: int
    journal_limit: int
    journal_cap: int
    sim_hour_seconds: int
    start_trucks: str
    daily_agent_model: str
    daily_agent_temperature: float
    daily_agent_timeout_s: float
    daily_agent_max_tokens: int
    daily_agent_retries: int
    daily_agent_history_days: int
    daily_agent_every_n_days: int

    @classmethod
    def from_scenario(cls, scenario: Scenario) -> SystemSettings:
        cargo = scenario.cargo
        return cls(
            day_start=scenario.day_start.strftime("%H:%M"),
            day_end=scenario.day_end.strftime("%H:%M"),
            dialog_cutoff_min=scenario.dialog_cutoff_min,
            default_local=scenario.speed.default_local,
            speed_kmh=scenario.speed_kmh,
            load_unload_hours=scenario.load_unload_hours,
            empty_cost_rub_per_km=scenario.empty_cost_rub_per_km,
            open_dialogs_max=scenario.policy.open_dialogs_max,
            carrier_per_day=cargo.carrier_per_day,
            forwarder_per_day=cargo.forwarder_per_day,
            shared_per_day=cargo.shared_per_day,
            shared_min=cargo.shared_min,
            shared_max=cargo.shared_max,
            expire_days=cargo.expire_days,
            ladder_step_hours=cargo.ladder_step_hours,
            unclaimed_raise_pct=cargo.unclaimed_raise_pct,
            unclaimed_raise_max_carrier_pct=cargo.unclaimed_raise_max_carrier_pct,
            unclaimed_raise_max_group_pct=cargo.unclaimed_raise_max_group_pct,
            journal_query_limit=JOURNAL_QUERY_LIMIT,
            journal_limit_max=JOURNAL_LIMIT_MAX,
            journal_limit=JOURNAL_LIMIT,
            journal_cap=JOURNAL_CAP,
            sim_hour_seconds=SIM_HOUR_SECONDS,
            start_trucks=scenario.policy.start_trucks,
            daily_agent_model=DEFAULT_MODEL,
            daily_agent_temperature=DEFAULT_TEMPERATURE,
            daily_agent_timeout_s=DEFAULT_TIMEOUT_S,
            daily_agent_max_tokens=DEFAULT_MAX_TOKENS,
            daily_agent_retries=DEFAULT_RETRIES,
            daily_agent_history_days=DEFAULT_HISTORY_DAYS,
            daily_agent_every_n_days=DEFAULT_EVERY_N_DAYS,
        )

    @classmethod
    def parse(cls, payload: Any, *, company_count: int, presets: frozenset[int]) -> SystemSettings:
        if not isinstance(payload, dict):
            raise SettingsError("Ожидается объект JSON")
        data = cast(dict[str, Any], payload)
        day = _object(data, "day", "День")
        speed = _object(data, "speed", "Скорость")
        movement = _object(data, "movement", "Движение")
        policy = _object(data, "policy", "Диалоги")
        cargo = _object(data, "cargo", "Грузы")
        journal = _object(data, "journal", "Журнал")
        day_start = _hhmm(_need(day, "start", "Начало дня"), "Начало дня")
        day_end = _hhmm(_need(day, "end", "Конец дня"), "Конец дня")
        if day_end <= day_start:
            raise SettingsError("День: конец не позже начала, длина дня 0")
        dialog_cutoff_min = _non_negative_int(
            _need(day, "dialog_cutoff_min", "Не начинать диалог за, минут"),
            "Не начинать диалог за, минут",
        )
        start_minutes = int(day_start[:2]) * 60 + int(day_start[3:5])
        end_minutes = int(day_end[:2]) * 60 + int(day_end[3:5])
        if dialog_cutoff_min * 60 >= (end_minutes - start_minutes) * 60:
            raise SettingsError("Пауза диалогов покрывает весь рабочий день")
        default_local = _preset(
            _need(speed, "default_local", "Скорость по умолчанию"),
            presets,
        )
        shared_min = _positive_int(
            _need(cargo, "shared_min", "Общий лот, минимум компаний"), "Общий лот, минимум компаний"
        )
        shared_max = _positive_int(
            _need(cargo, "shared_max", "Общий лот, максимум компаний"), "Общий лот, максимум компаний"
        )
        if not 1 <= shared_min <= shared_max <= company_count:
            raise SettingsError(f"Общий лот: нужно 1 ≤ минимум ≤ максимум ≤ {company_count}")
        start_trucks = _need(policy, "start_trucks", "Расстановка машин")
        if not isinstance(start_trucks, str) or start_trucks not in START_TRUCKS:
            raise SettingsError("Расстановка машин: нужно random или home")
        (
            daily_agent_model,
            daily_agent_temperature,
            daily_agent_timeout_s,
            daily_agent_max_tokens,
            daily_agent_retries,
            daily_agent_history_days,
            daily_agent_every_n_days,
        ) = _agent_settings(data)
        return cls(
            day_start=day_start,
            day_end=day_end,
            dialog_cutoff_min=dialog_cutoff_min,
            default_local=default_local,
            speed_kmh=_truck_speed(movement),
            load_unload_hours=_load_unload_hours(movement),
            empty_cost_rub_per_km=_empty_cost_rub_per_km(movement),
            open_dialogs_max=_positive_int(
                _need(policy, "open_dialogs_max", "Открытых диалогов"),
                "Открытых диалогов",
            ),
            carrier_per_day=_positive_float(_need(cargo, "carrier_per_day", "Грузов ТК в сутки"), "Грузов ТК в сутки"),
            forwarder_per_day=_positive_float(
                _need(cargo, "forwarder_per_day", "Грузов экспедитора в сутки"),
                "Грузов экспедитора в сутки",
            ),
            shared_per_day=_positive_float(
                _need(cargo, "shared_per_day", "Общих лотов в сутки"), "Общих лотов в сутки"
            ),
            shared_min=shared_min,
            shared_max=shared_max,
            expire_days=_positive_int(_need(cargo, "expire_days", "Срок снятия, сутки"), "Срок снятия, сутки"),
            ladder_step_hours=_positive_int(
                _need(cargo, "ladder_step_hours", "Шаг лестницы, часы"),
                "Шаг лестницы, часы",
            ),
            unclaimed_raise_pct=_non_negative_float(
                cargo.get("unclaimed_raise_pct", DEFAULT_UNCLAIMED_RAISE_PCT),
                "Повышение за шаг, пока груз не взяли",
            ),
            unclaimed_raise_max_carrier_pct=_non_negative_float(
                cargo.get("unclaimed_raise_max_carrier_pct", DEFAULT_UNCLAIMED_RAISE_MAX_CARRIER_PCT),
                "Максимум, прямой груз ТК",
            ),
            unclaimed_raise_max_group_pct=_non_negative_float(
                cargo.get("unclaimed_raise_max_group_pct", DEFAULT_UNCLAIMED_RAISE_MAX_GROUP_PCT),
                "Максимум, экспедитор или группа",
            ),
            journal_query_limit=_positive_int(
                _need(journal, "journal_query_limit", "Запрос журнала на главной"),
                "Запрос журнала на главной",
            ),
            journal_limit_max=_positive_int(
                _need(journal, "journal_limit_max", "Потолок журнала"),
                "Потолок журнала",
            ),
            journal_limit=_positive_int(
                _need(journal, "journal_limit", "Лимит журнала по умолчанию"),
                "Лимит журнала по умолчанию",
            ),
            journal_cap=_positive_int(_need(journal, "journal_cap", "Журнал сессии, строк"), "Журнал сессии, строк"),
            sim_hour_seconds=_positive_int(
                _need(data, "sim_hour_seconds", "Час диалогов, секунды"),
                "Час диалогов, секунды",
            ),
            start_trucks=start_trucks,
            daily_agent_model=daily_agent_model,
            daily_agent_temperature=daily_agent_temperature,
            daily_agent_timeout_s=daily_agent_timeout_s,
            daily_agent_max_tokens=daily_agent_max_tokens,
            daily_agent_retries=daily_agent_retries,
            daily_agent_history_days=daily_agent_history_days,
            daily_agent_every_n_days=daily_agent_every_n_days,
        )

    def daily_call(self) -> DailyCallConfig:
        return DailyCallConfig(
            model=self.daily_agent_model,
            temperature=self.daily_agent_temperature,
            timeout_s=self.daily_agent_timeout_s,
            max_tokens=self.daily_agent_max_tokens,
            retries=self.daily_agent_retries,
            history_days=self.daily_agent_history_days,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": {
                "start": self.day_start,
                "end": self.day_end,
                "dialog_cutoff_min": self.dialog_cutoff_min,
            },
            "speed": {"default_local": self.default_local},
            "movement": {
                "speed_kmh": self.speed_kmh,
                "load_unload_hours": self.load_unload_hours,
                "empty_cost_rub_per_km": self.empty_cost_rub_per_km,
            },
            "policy": {
                "open_dialogs_max": self.open_dialogs_max,
                "start_trucks": self.start_trucks,
            },
            "cargo": {
                "carrier_per_day": self.carrier_per_day,
                "forwarder_per_day": self.forwarder_per_day,
                "shared_per_day": self.shared_per_day,
                "shared_min": self.shared_min,
                "shared_max": self.shared_max,
                "expire_days": self.expire_days,
                "ladder_step_hours": self.ladder_step_hours,
                "unclaimed_raise_pct": self.unclaimed_raise_pct,
                "unclaimed_raise_max_carrier_pct": self.unclaimed_raise_max_carrier_pct,
                "unclaimed_raise_max_group_pct": self.unclaimed_raise_max_group_pct,
            },
            "journal": {
                "journal_query_limit": self.journal_query_limit,
                "journal_limit_max": self.journal_limit_max,
                "journal_limit": self.journal_limit,
                "journal_cap": self.journal_cap,
            },
            "sim_hour_seconds": self.sim_hour_seconds,
            "agent": {
                "model": self.daily_agent_model,
                "temperature": self.daily_agent_temperature,
                "timeout_s": self.daily_agent_timeout_s,
                "max_tokens": self.daily_agent_max_tokens,
                "retries": self.daily_agent_retries,
                "history_days": self.daily_agent_history_days,
                "every_n_days": self.daily_agent_every_n_days,
            },
        }


def system_settings_path() -> Path:
    return runtime_dir() / "system_settings.json"


def load_system_settings(scenario: Scenario, path: Path) -> SystemSettings:
    if not path.is_file():
        return SystemSettings.from_scenario(scenario)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SettingsError("Файл настроек повреждён") from exc
    return SystemSettings.parse(
        raw,
        company_count=len(scenario.companies),
        presets=scenario.speed.presets,
    )


def write_system_settings(path: Path, settings: SystemSettings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(settings.to_dict(), ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _with_system_policy(policy: Policy, settings: SystemSettings) -> Policy:
    """Только поля страницы системы. Маржа и окна компании остаются при ней."""
    return replace(
        policy,
        open_dialogs_max=settings.open_dialogs_max,
        start_trucks=settings.start_trucks,
    )


def apply_system_settings(scenario: Scenario, settings: SystemSettings) -> Scenario:
    """Новый замороженный сценарий. Лимит диалогов и расстановка машин — у всех, остальная политика компании не сбрасывается."""
    policy = _with_system_policy(scenario.policy, settings)
    companies = tuple(
        replace(company, policy=_with_system_policy(company.policy, settings)) for company in scenario.companies
    )
    cargo = replace(
        scenario.cargo,
        carrier_per_day=settings.carrier_per_day,
        forwarder_per_day=settings.forwarder_per_day,
        shared_per_day=settings.shared_per_day,
        shared_min=settings.shared_min,
        shared_max=settings.shared_max,
        expire_days=settings.expire_days,
        ladder_step_hours=settings.ladder_step_hours,
        unclaimed_raise_pct=settings.unclaimed_raise_pct,
        unclaimed_raise_max_carrier_pct=settings.unclaimed_raise_max_carrier_pct,
        unclaimed_raise_max_group_pct=settings.unclaimed_raise_max_group_pct,
    )
    speed = replace(scenario.speed, default_local=settings.default_local)
    return replace(
        scenario,
        policy=policy,
        companies=companies,
        cargo=cargo,
        speed=speed,
        day_start=_clock(settings.day_start),
        day_end=_clock(settings.day_end),
        dialog_cutoff_min=settings.dialog_cutoff_min,
        speed_kmh=settings.speed_kmh,
        load_unload_hours=settings.load_unload_hours,
        empty_cost_rub_per_km=settings.empty_cost_rub_per_km,
    )


def _object(payload: dict[str, Any], key: str, label: str) -> dict[str, Any]:
    if key not in payload:
        raise SettingsError(f"Нет блока «{label}»")
    value = payload[key]
    if not isinstance(value, dict):
        raise SettingsError(f"Блок «{label}» должен быть объектом")
    return cast(dict[str, Any], value)


def _need(row: dict[str, Any], key: str, label: str) -> Any:
    if key not in row:
        raise SettingsError(f"Нет поля «{label}»")
    return row[key]


def _load_unload_hours(movement: dict[str, Any]) -> float:
    """Нет поля — 2 часа на стоянку. Старые файлы без ключа получают дефолт сценария."""
    if "load_unload_hours" not in movement:
        return 2.0
    return _non_negative_float(movement["load_unload_hours"], "Длительность погрузки/разгрузки, ч")


def _empty_cost_rub_per_km(movement: dict[str, Any]) -> float:
    """₽/км порожнего. Старый ключ empty_cost_factor — доля от 75 ₽/км (дефолт ТК1)."""
    if "empty_cost_rub_per_km" in movement:
        return _non_negative_float(
            movement["empty_cost_rub_per_km"],
            "Себестоимость порожнего пробега, ₽/км",
        )
    if "empty_cost_factor" in movement:
        factor = _non_negative_float(movement["empty_cost_factor"], "Себестоимость порожнего пробега, ₽/км")
        return factor * _LEGACY_LOADED_RUB_PER_KM
    raise SettingsError("Нет поля «Себестоимость порожнего пробега, ₽/км»")


def _truck_speed(movement: dict[str, Any]) -> int:
    """Нет поля — 70 км/ч. Неположительное и не целое отвергаются, файл не переписывается."""
    if "speed_kmh" not in movement:
        return DEFAULT_TRUCK_SPEED_KMH
    return _positive_int(movement["speed_kmh"], "Скорость, км/ч")


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SettingsError(f"{label}: нужно целое число больше 0")
    return value


def _non_negative_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SettingsError(f"{label}: нужно целое число от 0")
    return value


def _positive_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or float(value) <= 0:
        raise SettingsError(f"{label}: нужно число больше 0")
    return float(value)


def _non_negative_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or float(value) < 0:
        raise SettingsError(f"{label}: нужно число от 0")
    return float(value)


def _preset(value: Any, presets: frozenset[int]) -> int:
    allowed = ", ".join(str(item) for item in sorted(presets))
    if isinstance(value, bool) or not isinstance(value, int) or value not in presets:
        raise SettingsError(f"Скорость по умолчанию: нужно одно из {allowed}")
    return value


def _hhmm(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise SettingsError(f"{label}: ожидается ЧЧ:ММ")
    try:
        hour, minute = value.split(":")
        parsed = time(int(hour), int(minute))
    except (ValueError, TypeError):
        raise SettingsError(f"{label}: ожидается ЧЧ:ММ") from None
    if parsed.isoformat(timespec="minutes") != value:
        raise SettingsError(f"{label}: ожидается ЧЧ:ММ")
    return value


def _model_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or any(char.isspace() for char in value):
        raise SettingsError("Модель дневного агента: нужно непустое имя без пробелов")
    return value.strip()


def _temperature(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError("Температура: нужно число от 0 до 2")
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > 2:
        raise SettingsError("Температура: нужно число от 0 до 2")
    return number


def _timeout_s(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError("Таймаут вызова, секунды: нужно число больше 0")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise SettingsError("Таймаут вызова, секунды: нужно число больше 0")
    return number


def _retries(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
        raise SettingsError("Повтор вызова: нужно 0 или 1")
    return value


def _history_days(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 90:
        raise SettingsError("История дней: нужно целое число от 1 до 90")
    return value


def _every_n_days(value: Any) -> int:
    """Неположительное отвергаем: иначе расписание делило бы на ноль."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SettingsError("Раз в сколько дней: нужно целое число больше 0")
    return value


def _optional(row: dict[str, Any], key: str, fallback: Any, parse: Any) -> Any:
    if key not in row:
        return fallback
    return parse(row[key])


def _agent_settings(
    data: dict[str, Any],
) -> tuple[str, float, float, int, int, int, int]:
    if "agent" not in data:
        return (
            DEFAULT_MODEL,
            DEFAULT_TEMPERATURE,
            DEFAULT_TIMEOUT_S,
            DEFAULT_MAX_TOKENS,
            DEFAULT_RETRIES,
            DEFAULT_HISTORY_DAYS,
            DEFAULT_EVERY_N_DAYS,
        )
    agent = _object(data, "agent", "Дневной агент")
    return (
        _model_name(_need(agent, "model", "Модель дневного агента")),
        _optional(agent, "temperature", DEFAULT_TEMPERATURE, _temperature),
        _optional(agent, "timeout_s", DEFAULT_TIMEOUT_S, _timeout_s),
        _optional(
            agent,
            "max_tokens",
            DEFAULT_MAX_TOKENS,
            lambda value: _positive_int(value, "max_tokens"),
        ),
        _optional(agent, "retries", DEFAULT_RETRIES, _retries),
        _optional(agent, "history_days", DEFAULT_HISTORY_DAYS, _history_days),
        _optional(agent, "every_n_days", DEFAULT_EVERY_N_DAYS, _every_n_days),
    )


def _clock(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))
