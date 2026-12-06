"""Архив прогонов длиннее двух недель. Отдельный SQLite, не живая база дашборда.

Длительность — разница часов симуляции (``clock.now - clock.start``), не настенное время.
Ночь в этих часах уже перескочена, поэтому 14 суток — четырнадцать календарных суток прогона.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from tksim.algorithm import PARAM_SPECS
from tksim.resources import runtime_dir
from tksim.scenario import Scenario
from tksim.sim.runner import WorldSim
from tksim.store.sqlite import migrate_run_columns
from tksim.web.settings import SystemSettings
from tksim.world.clock import MSK, ensure_msk

# Две недели по часам рейса. Короче — при сбросе и перезапуске не пишем.
MIN_SIM_DURATION = timedelta(days=14)

SCHEMA = """
CREATE TABLE IF NOT EXISTS saved_run (
    id TEXT PRIMARY KEY,
    seed INTEGER NOT NULL,
    sim_start TEXT NOT NULL,
    sim_end TEXT NOT NULL,
    elapsed_seconds INTEGER NOT NULL,
    saved_at TEXT NOT NULL,
    rates_kind TEXT NOT NULL,
    rates_label TEXT NOT NULL,
    rates_captured_on TEXT,
    model_enabled INTEGER NOT NULL,
    log_source TEXT NOT NULL,
    journal_count INTEGER NOT NULL,
    settings_json TEXT NOT NULL,
    finance_json TEXT NOT NULL,
    journal_json TEXT NOT NULL
);
"""

_FIELD_LABELS: dict[str, str] = {spec.key: spec.label for spec in PARAM_SPECS}
_FIELD_LABELS.update(
    {
        "home": "домашний город",
        "fixed_cost_rub_per_month": "фиксированные расходы, ₽/мес",
        "max_open_trips": "незавершённых рейсов",
        "margin_pct": "маржа, %",
        "margin_floor_pct": "пол маржи, %",
        "margin_lift_max_pct": "потолок маржи, %",
        "margin_cut_after_min": "снижение маржи через, мин",
        "margin_cut_points": "снижение маржи, п.п.",
        "next_round_hours": "пауза раунда, ч",
        "fanout_local": "опрос своих ТК",
        "fanout_panda": "опрос чужих ТК",
        "cancel_rating_penalty": "штраф рейтинга за срыв",
        "delivery_rating_increment": "рейтинг за доставку",
        "cost_rub_per_km": "себестоимость гружёного, ₽/км",
        "empty_cost_rub_per_km": "себестоимость порожнего, ₽/км",
        "second_leg_profit_lift_pct": "прибавка второго плеча, %",
        "rate_refresh_hours": "свежесть ставки, ч",
        "fleet_size": "машин",
        "forwarder_collect_min": "окно сбора, мин",
        "forwarder_collect_floor_real_s": "пол окна сбора, с",
        "forwarder_deal_wait_min": "ожидание сделки, мин",
        "forwarder_deal_wait_floor_real_s": "пол ожидания сделки, с",
        "carrier_offer_window_min": "окно ответа ТК, от",
        "carrier_offer_window_max": "окно ответа ТК, до",
        "carrier_stall_max_min": "пауза ради выгодного, мин",
        "carrier_stall_floor_real_s": "пол паузы, с",
    }
)
_SYSTEM_LABELS: dict[str, str] = {
    "day.start": "начало дня",
    "day.end": "конец дня",
    "dialog_cutoff_min": "не начинать диалог за, мин",
    "speed.default_local": "скорость по умолчанию",
    "movement.speed_kmh": "скорость машины, км/ч",
    "movement.load_unload_hours": "погрузка и выгрузка, ч",
    "policy.open_dialogs_max": "открытых диалогов",
    "policy.start_trucks": "расстановка машин",
    "cargo.carrier_per_day": "свои грузы ТК в сутки",
    "cargo.forwarder_per_day": "свои грузы экспедитора в сутки",
    "cargo.shared_per_day": "общий лот в сутки",
    "cargo.shared_min": "общий лот, компаний от",
    "cargo.shared_max": "общий лот, компаний до",
    "cargo.expire_days": "срок снятия, сут",
    "cargo.ladder_step_hours": "шаг лестницы, ч",
    "cargo.unclaimed_raise_pct": "шаг лестницы, %",
    "cargo.solo_start_markup_pct": "старт соло, % к средней",
    "cargo.solo_ceiling_markup_pct": "потолок соло, %",
    "sim_hour_seconds": "час диалогов, с",
    "agent.model": "модель",
    "agent.temperature": "temperature",
    "agent.timeout_s": "таймаут модели, с",
    "agent.max_tokens": "max_tokens",
    "agent.retries": "повторы модели",
    "agent.history_days": "история модели, сут",
    "agent.every_n_days": "модель раз в, сут",
}


def saved_runs_path() -> Path:
    """Архив рядом с настройками. Не файл живого прогона во временном каталоге."""
    return runtime_dir() / "saved_runs.sqlite"


def refuse_same_file(archive: Path, live: Path) -> None:
    """Архив не должен быть живой базой: иначе сохранение затрёт прогон, а перезапуск сотрёт архив."""
    if Path(archive).resolve() == Path(live).resolve():
        raise ValueError("Архив прогонов не может быть файлом живой базы")


def sim_elapsed(start: datetime, end: datetime) -> timedelta:
    """Сколько прошло по часам симуляции. Настенные часы сюда не входят."""
    ensure_msk(start)
    ensure_msk(end)
    return end - start


def long_enough(start: datetime, end: datetime) -> bool:
    """Прогон от двух недель: 14 суток часов симуляции, включая ровно 14."""
    return sim_elapsed(start, end) >= MIN_SIM_DURATION


def settings_document(
    scenario: Scenario,
    system: SystemSettings,
    *,
    seed: int,
    model_enabled: bool,
    rates: dict[str, Any],
) -> dict[str, Any]:
    """Настройки, с которыми прогон закончился: система, компании и схемы."""
    from tksim.web.company_settings import patch_from_company

    companies: list[dict[str, Any]] = []
    for company in scenario.companies:
        row: dict[str, Any] = {
            "id": company.company_id,
            "name": company.name,
            "kind": company.kind,
            "color": company.color,
            "settings": patch_from_company(scenario, company.company_id).to_dict(),
        }
        if company.kind == "carrier":
            row["algorithm"] = company.flow.to_dict()
        else:
            row["algorithm"] = company.forwarder_flow.to_dict()
        companies.append(row)
    return {
        "seed": seed,
        "model_enabled": model_enabled,
        "rates": {
            "kind": rates.get("kind"),
            "label": rates.get("label"),
            "captured_on": rates.get("captured_on"),
        },
        "system": system.to_dict(),
        "companies": companies,
    }


def finance_document(sim: WorldSim) -> list[dict[str, Any]]:
    """Признанная прибыль на конец прогона. Фиксированные за закрытые дни дописываются здесь же.

    Состав строки — тот же, что у вкладки «Итоги»: выручка и себестоимость сделок,
    фиксированные, маржа сделок (выручка − себестоимость) и итог с фиксированными.
    """
    for company in sim.engine.scenario.companies:
        sim.earned_profit(company.company_id)
    rows: list[dict[str, Any]] = []
    for company in sim.engine.scenario.companies:
        revenue = cost = fixed = 0
        for entry in sim.ledger:
            if entry.company_id != company.company_id or not entry.recognized:
                continue
            if entry.cost_kind == "fixed_day":
                fixed += entry.cost_rub
            else:
                revenue += entry.revenue_rub
                cost += entry.cost_rub
        rows.append(
            {
                "id": company.company_id,
                "name": company.name,
                "kind": company.kind,
                "color": company.color,
                "earned_rub": sim.earned_profit(company.company_id),
                "revenue_rub": revenue,
                "cost_rub": cost,
                "fixed_rub": fixed,
                "margin_rub": revenue - cost,
            }
        )
    return rows


class RunArchive:
    """Один файл архива. Каждое обращение открывает соединение и закрывает его."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def put(
        self,
        *,
        run_id: str,
        seed: int,
        sim_start: datetime,
        sim_end: datetime,
        rates: dict[str, Any],
        model_enabled: bool,
        log_source: str,
        settings: dict[str, Any],
        finance: list[dict[str, Any]],
        journal: list[dict[str, Any]],
        live_path: Path | None = None,
    ) -> bool:
        """Записать прогон. ``False`` — короче двух недель или эта запись уже есть.

        Уже сохранённый экземпляр не переписывается: полный журнал со сброса не затирается
        событиями движка при следующем запуске.
        """
        if live_path is not None:
            refuse_same_file(self.path, live_path)
        if not long_enough(sim_start, sim_end):
            return False
        elapsed = int(sim_elapsed(sim_start, sim_end).total_seconds())
        saved_at = datetime.now(MSK).isoformat()
        with self._connect() as conn:
            if _exists(conn, run_id):
                return False
            conn.execute(
                """
                INSERT INTO saved_run (
                    id, seed, sim_start, sim_end, elapsed_seconds, saved_at,
                    rates_kind, rates_label, rates_captured_on, model_enabled,
                    log_source, journal_count, settings_json, finance_json, journal_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    seed,
                    ensure_msk(sim_start).isoformat(),
                    ensure_msk(sim_end).isoformat(),
                    elapsed,
                    saved_at,
                    str(rates.get("kind") or ""),
                    str(rates.get("label") or ""),
                    _optional_text(rates.get("captured_on")),
                    1 if model_enabled else 0,
                    log_source,
                    len(journal),
                    _dump(settings),
                    _dump(finance),
                    _dump(journal),
                ),
            )
        return True

    def list_summaries(self) -> list[dict[str, Any]]:
        """Список без журнала и без полного снимка настроек: страница сравнивает итоги."""
        if not self.path.is_file():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, seed, sim_start, sim_end, elapsed_seconds, saved_at,
                       rates_kind, rates_label, rates_captured_on, model_enabled,
                       log_source, journal_count, finance_json
                FROM saved_run
                ORDER BY saved_at DESC, id DESC
                """
            ).fetchall()
        return [_summary(row) for row in rows]

    def contains(self, run_id: str) -> bool:
        if not self.path.is_file():
            return False
        with self._connect() as conn:
            return _exists(conn, run_id)

    def get(self, run_id: str) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM saved_run WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        payload = _summary(row)
        payload["settings"] = _load(row["settings_json"])
        payload["journal"] = _load(row["journal_json"])
        return payload

    def compare(self, run_ids: list[str]) -> dict[str, Any]:
        """Итоги выбранных прогонов и поля настроек, которые у них различаются."""
        found: list[dict[str, Any]] = []
        for run_id in run_ids:
            row = self.get(run_id)
            if row is None:
                raise KeyError(run_id)
            found.append(row)
        summaries = [{key: value for key, value in row.items() if key not in {"settings", "journal"}} for row in found]
        return {"runs": summaries, "diffs": _diffs(found)}

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def salvage_live(live: Path, archive: Path) -> str | None:
    """Дописать оборванный прогон из живой базы, если он от двух недель и в архиве его ещё нет.

    Журнал дашборда живёт в памяти процесса. После обрыва остаются события движка,
    проводки и настройки, записанные на диск. Файл живой базы эта функция не удаляет и не переписывает.
    """
    live = Path(live)
    archive = Path(archive)
    if not live.is_file():
        return None
    refuse_same_file(archive, live)
    snapshot = _read_live(live)
    if snapshot is None:
        return None
    run_id, seed, sim_start, sim_end, finance_rows, journal, rates = snapshot
    if not long_enough(sim_start, sim_end):
        return None
    if RunArchive(archive).contains(run_id):
        return None
    settings = _settings_from_disk(seed, rates)
    companies = settings.get("companies")
    finance = _merge_finance(finance_rows, companies if isinstance(companies, list) else [])
    saved = RunArchive(archive).put(
        run_id=run_id,
        seed=seed,
        sim_start=sim_start,
        sim_end=sim_end,
        rates=rates,
        model_enabled=bool(settings.get("model_enabled")),
        log_source="engine",
        settings=settings,
        finance=finance,
        journal=journal,
        live_path=live,
    )
    return run_id if saved else None


def _settings_from_disk(seed: int, rates: dict[str, Any]) -> dict[str, Any]:
    """Настройки компаний и системы с диска. Источник ставок — из живой базы, не текущий снимок."""
    from tksim.scenario import ScenarioError, load_scenario
    from tksim.web.algorithm import algorithm_path, load_algorithm_overlay
    from tksim.web.company_settings import company_settings_path, load_company_overlay
    from tksim.web.forwarder_algorithm import forwarder_algorithm_path, load_overlay
    from tksim.web.session import load_model_enabled, model_switch_path
    from tksim.web.settings import SettingsError, apply_system_settings, load_system_settings, system_settings_path

    try:
        scenario = load_scenario()
        settings_path = system_settings_path()
        system = load_system_settings(scenario, settings_path)
        scenario = apply_system_settings(scenario, system)
        scenario = load_company_overlay(scenario, company_settings_path())
        scenario = load_algorithm_overlay(scenario, algorithm_path())
        scenario = load_overlay(scenario, forwarder_algorithm_path(algorithm_path()))
        return settings_document(
            scenario,
            system,
            seed=seed,
            model_enabled=load_model_enabled(model_switch_path(settings_path)),
            rates=rates,
        )
    except (SettingsError, ScenarioError, OSError, json.JSONDecodeError, ValueError):
        return {
            "seed": seed,
            "model_enabled": False,
            "rates": rates,
            "system": {},
            "companies": [],
            "unavailable": True,
        }


def _read_live(
    path: Path,
) -> tuple[str, int, datetime, datetime, dict[str, dict[str, int]], list[dict[str, Any]], dict[str, Any]] | None:
    _prepare_live(path)
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        _reraise_if_unreadable(exc)
        return None
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        try:
            row = conn.execute(
                """
                SELECT seed, sim_start, sim_now, instance_id, rates_kind, rates_label, rates_captured_on
                FROM run LIMIT 1
                """
            ).fetchone()
        except sqlite3.Error as exc:
            _reraise_if_unreadable(exc)
            if "no such table" in str(exc).lower():
                return None
            raise
        if row is None or not isinstance(row["instance_id"], str) or not row["instance_id"]:
            return None
        if not isinstance(row["sim_start"], str):
            return None
        start = ensure_msk(datetime.fromisoformat(row["sim_start"]))
        end_text = row["sim_now"] if isinstance(row["sim_now"], str) else _latest_stamp(conn)
        if not isinstance(end_text, str):
            return None
        end = ensure_msk(datetime.fromisoformat(end_text))
        if not long_enough(start, end):
            return None
        finance = _ledger_totals(conn)
        journal = _engine_journal(conn)
        seed = row["seed"]
        if isinstance(seed, bool) or not isinstance(seed, int):
            return None
        return row["instance_id"], seed, start, end, finance, journal, _stored_rates(row)
    finally:
        conn.close()


def _prepare_live(path: Path) -> None:
    """Прежняя схема получает недостающие поля. Повреждённый или занятый файл не молчит."""
    try:
        conn = sqlite3.connect(path, timeout=2.0)
    except sqlite3.Error as exc:
        _reraise_if_unreadable(exc)
        return
    try:
        conn.row_factory = sqlite3.Row
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "run" not in names:
            return
        migrate_run_columns(conn)
        missing = conn.execute(
            "SELECT id FROM run WHERE instance_id IS NULL OR instance_id = ''"
        ).fetchall()
        for row in missing:
            conn.execute(
                "UPDATE run SET instance_id = ? WHERE id = ?",
                (uuid.uuid4().hex, row["id"]),
            )
        if missing:
            conn.commit()
    except sqlite3.Error as exc:
        _reraise_if_unreadable(exc)
        raise
    finally:
        conn.close()


def _stored_rates(row: sqlite3.Row) -> dict[str, Any]:
    kind = row["rates_kind"] if isinstance(row["rates_kind"], str) and row["rates_kind"] else "unknown"
    label = (
        row["rates_label"]
        if isinstance(row["rates_label"], str) and row["rates_label"]
        else "ставки прогона не записаны"
    )
    captured = row["rates_captured_on"] if isinstance(row["rates_captured_on"], str) else None
    return {"kind": kind, "label": label, "captured_on": captured}


def _latest_stamp(conn: sqlite3.Connection) -> str | None:
    latest: str | None = None
    for table in ("event", "ledger_entry"):
        try:
            found = conn.execute(f"SELECT MAX(sim_at) AS sim_at FROM {table}").fetchone()
        except sqlite3.Error:
            continue
        if found is None or not isinstance(found["sim_at"], str):
            continue
        if latest is None or found["sim_at"] > latest:
            latest = found["sim_at"]
    return latest


def _ledger_totals(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    try:
        rows = conn.execute(
            "SELECT company_id, revenue_rub, cost_rub, profit_rub, cost_kind FROM ledger_entry"
        ).fetchall()
    except sqlite3.Error:
        return totals
    for row in rows:
        company_id = row["company_id"]
        if not isinstance(company_id, str):
            continue
        bucket = totals.setdefault(company_id, {"revenue_rub": 0, "cost_rub": 0, "fixed_rub": 0, "earned_rub": 0})
        profit = int(row["profit_rub"])
        amount = int(row["cost_rub"])
        bucket["earned_rub"] += profit
        if row["cost_kind"] == "fixed_day":
            bucket["fixed_rub"] += amount
        else:
            bucket["revenue_rub"] += int(row["revenue_rub"])
            bucket["cost_rub"] += amount
    return totals


def _engine_journal(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT seq, sim_at, type, refs_json, payload_json FROM event ORDER BY seq"
        ).fetchall()
    except sqlite3.Error:
        return []
    journal: list[dict[str, Any]] = []
    for row in rows:
        detail: dict[str, Any] = {}
        refs = _load(row["refs_json"]) if isinstance(row["refs_json"], str) else {}
        payload = _load(row["payload_json"]) if isinstance(row["payload_json"], str) else {}
        if isinstance(refs, dict):
            detail.update(refs)
        if isinstance(payload, dict):
            detail.update(payload)
        journal.append(
            {
                "id": row["seq"],
                "sim_at": row["sim_at"],
                "type": row["type"],
                "companies": [],
                "title": str(row["type"]),
                "detail": detail,
            }
        )
    return journal


def _merge_finance(totals: dict[str, dict[str, int]], companies: list[Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for company in companies:
        if not isinstance(company, dict) or not isinstance(company.get("id"), str):
            continue
        company_id = str(company["id"])
        seen.add(company_id)
        bucket = totals.get(company_id, {"revenue_rub": 0, "cost_rub": 0, "fixed_rub": 0, "earned_rub": 0})
        rows.append(_finance_row(company_id, company, bucket))
    for company_id, bucket in totals.items():
        if company_id in seen:
            continue
        rows.append(_finance_row(company_id, {}, bucket))
    return rows


def _finance_row(company_id: str, company: dict[str, Any], bucket: dict[str, int]) -> dict[str, Any]:
    revenue = bucket["revenue_rub"]
    cost = bucket["cost_rub"]
    return {
        "id": company_id,
        "name": company.get("name") or company_id,
        "kind": company.get("kind") or "",
        "color": company.get("color") or "",
        "earned_rub": bucket["earned_rub"],
        "revenue_rub": revenue,
        "cost_rub": cost,
        "fixed_rub": bucket["fixed_rub"],
        "margin_rub": revenue - cost,
    }


def _summary(row: sqlite3.Row) -> dict[str, Any]:
    finance = _load(row["finance_json"])
    return {
        "id": row["id"],
        "seed": row["seed"],
        "sim_start": row["sim_start"],
        "sim_end": row["sim_end"],
        "elapsed_seconds": row["elapsed_seconds"],
        "saved_at": row["saved_at"],
        "rates_kind": row["rates_kind"],
        "rates_label": row["rates_label"],
        "rates_captured_on": row["rates_captured_on"],
        "model_enabled": bool(row["model_enabled"]),
        "log_source": row["log_source"],
        "journal_count": row["journal_count"],
        "companies": finance if isinstance(finance, list) else [],
    }


def _diffs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    model_values = {row["id"]: row["model_enabled"] for row in runs}
    if len(set(model_values.values())) > 1:
        diffs.append(
            {
                "scope": "run",
                "path": "model_enabled",
                "label": "дневной агент",
                "values": model_values,
            }
        )
    rate_values = {row["id"]: row["rates_label"] for row in runs}
    if len(set(rate_values.values())) > 1:
        diffs.append({"scope": "run", "path": "rates", "label": "ставки", "values": rate_values})
    systems = [(str(row["id"]), _as_dict(_as_dict(row.get("settings")).get("system"))) for row in runs]
    for path, values in _changed(_flatten(system) for _run_id, system in systems):
        diffs.append(
            {
                "scope": "system",
                "path": path,
                "label": _SYSTEM_LABELS.get(path, path),
                "values": {run_id: values[index] for index, (run_id, _system) in enumerate(systems)},
            }
        )
    by_company: dict[str, dict[str, dict[str, Any]]] = {}
    names: dict[str, str] = {}
    schemes: dict[str, dict[str, str]] = {}
    for row in runs:
        companies = _as_dict(row.get("settings")).get("companies")
        if not isinstance(companies, list):
            continue
        for company in companies:
            if not isinstance(company, dict) or not isinstance(company.get("id"), str):
                continue
            company_id = str(company["id"])
            names[company_id] = str(company.get("name") or company_id)
            by_company.setdefault(company_id, {})[row["id"]] = _as_dict(company.get("settings"))
            schemes.setdefault(company_id, {})[row["id"]] = _scheme_signature(company.get("algorithm"))
    for company_id in names:
        present = by_company.get(company_id, {})
        flat = [_flatten(present.get(row["id"], {})) for row in runs]
        for path, values in _changed(flat):
            diffs.append(
                {
                    "scope": "company",
                    "company_id": company_id,
                    "path": path,
                    "label": f"{names[company_id]} · {_FIELD_LABELS.get(path, path)}",
                    "values": {row["id"]: values[index] for index, row in enumerate(runs)},
                }
            )
        signatures = [schemes.get(company_id, {}).get(row["id"], "") for row in runs]
        if len(set(signatures)) > 1:
            diffs.append(
                {
                    "scope": "scheme",
                    "company_id": company_id,
                    "path": "algorithm",
                    "label": f"{names[company_id]} · схема",
                    "values": {},
                }
            )
    return diffs


def _changed(flats: Any) -> list[tuple[str, list[Any]]]:
    rows = list(flats)
    if not rows:
        return []
    keys: set[str] = set()
    for flat in rows:
        keys.update(flat)
    changed: list[tuple[str, list[Any]]] = []
    for key in sorted(keys):
        values = [flat.get(key) for flat in rows]
        if any(not _same(values[0], value) for value in values[1:]):
            changed.append((key, values))
    return changed


def _flatten(payload: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in payload.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{path}."))
        else:
            flat[path] = value
    return flat


def _scheme_signature(algorithm: Any) -> str:
    """Блоки и связи. Числа верхнего уровня схемы уже видны в настройках компании."""
    if not isinstance(algorithm, dict):
        return _dump(algorithm)
    body = {"nodes": algorithm.get("nodes"), "edges": algorithm.get("edges")}
    return _dump(body)


def _same(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool):
        return float(left) == float(right)
    if left == right:
        return True
    return False


def _reraise_if_unreadable(exc: sqlite3.Error) -> None:
    """Занятый или повреждённый файл нельзя считать пустым прогоном: запуск его сотрёт."""
    text = str(exc).lower()
    if any(phrase in text for phrase in ("locked", "not a database", "malformed", "disk i/o", "unable to open")):
        raise exc


def _exists(conn: sqlite3.Connection, run_id: str) -> bool:
    found = conn.execute("SELECT 1 FROM saved_run WHERE id = ?", (run_id,)).fetchone()
    return found is not None


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load(text: str) -> Any:
    return json.loads(text)
