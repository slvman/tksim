"""Архив прогона: журнал SQLite и настройки, которые его породили.

Формат 1 — каталог:

- ``manifest.json`` — срок, зерно, итоги компаний, список комментариев;
- ``log.sqlite`` — события, рейсы, проводки;
- копии json настроек, если они были (``system_settings.json``,
  ``company_settings.json``, ``carrier_algorithms.json``, ``forwarder_algorithms.json``);
- ``comments.json`` — те же комментарии, что в манифесте.

Это архив цикла улучшения: каталог на каждый прогон, с комментариями.
Сохранение при сбросе дашборда — другой файл, ``saved_runs.sqlite``
(``tksim.web.archive``), порог 14 суток часов симуляции. Цикл тот файл не
подменяет. Месяц длиннее порога, поэтому цикл архивирует каждый прогон сам.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from tksim.store.sqlite import Store
from tksim.world.clock import ensure_msk

ARCHIVE_FORMAT = 1
RESTART_MIN_DAYS = 14
LOG_NAME = "log.sqlite"
SETTINGS_FILES = (
    "system_settings.json",
    "company_settings.json",
    "carrier_algorithms.json",
    "forwarder_algorithms.json",
)


def default_archive_root() -> Path:
    """Куда класть архивы перезапуска. Цикл улучшения хранит свои копии у себя."""
    from tksim.resources import runtime_dir

    return runtime_dir() / "archives"


def calendar_span_days(start: datetime, end: datetime) -> int:
    """Сколько календарных суток между датами симуляции, по Москве."""
    return (ensure_msk(end).date() - ensure_msk(start).date()).days


def restart_worth_saving(start: datetime, end: datetime) -> bool:
    """Перезапуск сохраняет прогон, только если он шёл не короче двух недель."""
    return calendar_span_days(start, end) >= RESTART_MIN_DAYS


def copy_settings(src: Path, dest: Path) -> list[str]:
    """Скопировать известные json настроек. Чужой каталог не переписывается."""
    if src.resolve() == dest.resolve():
        return [name for name in SETTINGS_FILES if (src / name).is_file()]
    dest.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for name in SETTINGS_FILES:
        source = src / name
        if source.is_file():
            shutil.copy2(source, dest / name)
            copied.append(name)
    return copied


def save_archive(
    directory: Path,
    *,
    archive_id: str,
    reason: str,
    seed: int,
    sim_start: datetime,
    sim_end: datetime,
    scenario_hash: str,
    rates_label: str,
    store: Store,
    settings_dir: Path,
    companies: Mapping[str, Mapping[str, int]],
    comments: Sequence[Mapping[str, Any]] | None = None,
    source: Mapping[str, Any] | None = None,
) -> Path:
    """Записать каталог архива. Журнал забирается из открытого ``store``.

    Если база уже лежит в ``directory/log.sqlite``, она остаётся на месте и
    только сбрасывает WAL. Иначе содержимое копируется, исходный файл не удаляется.
    """
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / LOG_NAME
    _settle_log(store, log_path)
    copied = copy_settings(settings_dir, directory)
    stored_comments = [dict(item) for item in comments] if comments else []
    manifest: dict[str, Any] = {
        "format": ARCHIVE_FORMAT,
        "archive_id": archive_id,
        "reason": reason,
        "seed": seed,
        "sim_start": ensure_msk(sim_start).isoformat(),
        "sim_end": ensure_msk(sim_end).isoformat(),
        "duration_days": calendar_span_days(sim_start, sim_end),
        "scenario_hash": scenario_hash,
        "rates_label": rates_label,
        "companies": {company_id: dict(companies[company_id]) for company_id in sorted(companies)},
        "settings": copied,
        "log": LOG_NAME,
        "comments": stored_comments,
    }
    if source is not None:
        manifest["source"] = dict(source)
    _write_json(directory / "manifest.json", manifest)
    _write_json(directory / "comments.json", stored_comments)
    return directory


def append_archive_comment(directory: Path, comment: Mapping[str, Any]) -> None:
    """Дописать комментарий в уже сохранённый архив: манифест и ``comments.json``."""
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json повреждён")
    comments = manifest.get("comments")
    if not isinstance(comments, list):
        comments = []
        manifest["comments"] = comments
    comments.append(dict(comment))
    _write_json(path, manifest)
    _write_json(directory / "comments.json", comments)


def save_rates_snapshot(directory: Path, source: Path | None) -> str | None:
    """Положить в архив байты снимка ставок и их sha256.

    Без файла (демо-заглушки нет или ставок нет) в манифесте пустые ``rates_file`` и ``rates_sha256``.
    """
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json повреждён")
    if source is None or not source.is_file():
        manifest["rates_file"] = None
        manifest["rates_sha256"] = None
        _write_json(manifest_path, manifest)
        return None
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    (directory / "rates.json").write_bytes(data)
    manifest["rates_file"] = "rates.json"
    manifest["rates_sha256"] = digest
    _write_json(manifest_path, manifest)
    return digest


def restrict_to_company(
    directory: Path,
    company_id: str,
    *,
    other_companies: Collection[str],
    visible_cargo_ids: Collection[str],
    visible_truck_ids: Collection[str],
    side: str = "carrier",
) -> None:
    """Оставить в архиве цикла только то, что видела одна компания.

    Чужие проводки, чужие машины, события без её участия и скрытые грузы удаляются.
    Из настроек остаются система, её числа и её схема. ``side="carrier"`` оставляет
    схему ТК и удаляет схемы экспедиторов. ``side="forwarder"`` — наоборот.
    """
    if side not in {"carrier", "forwarder"}:
        raise ValueError(f"неизвестная сторона схемы: {side}")
    log_path = directory / LOG_NAME
    if log_path.is_file():
        _restrict_log(
            log_path,
            company_id,
            other_companies=set(other_companies),
            cargos=set(visible_cargo_ids),
            trucks=set(visible_truck_ids),
        )
    _restrict_settings(directory, company_id, side)
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        return
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        return
    companies = manifest.get("companies")
    if isinstance(companies, dict) and company_id in companies:
        manifest["companies"] = {company_id: companies[company_id]}
    settings = manifest.get("settings")
    if isinstance(settings, list):
        manifest["settings"] = [name for name in settings if (directory / str(name)).is_file()]
    _write_json(manifest_path, manifest)


def close_store(store: Store) -> None:
    """Закрыть базу архива и убрать файлы WAL рядом с ней."""
    path = store.path
    store.close()
    _drop_sidecars(path)


def _settle_log(store: Store, dest: Path) -> None:
    store.flush()
    store.conn.execute("PRAGMA wal_checkpoint(FULL)")
    if store.path.resolve() == dest.resolve():
        return
    if dest.exists():
        dest.unlink()
    clone = sqlite3.connect(dest)
    try:
        store.conn.backup(clone)
        clone.commit()
    finally:
        clone.close()
    _drop_sidecars(dest)


def _restrict_log(
    path: Path,
    company_id: str,
    *,
    other_companies: set[str],
    cargos: set[str],
    trucks: set[str],
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM ledger_entry WHERE company_id != ?", (company_id,))
        conn.execute("DELETE FROM truck_snapshot WHERE company_id != ?", (company_id,))
        conn.execute(
            "DELETE FROM binding WHERE truck_id NOT IN (SELECT truck_id FROM truck_snapshot)",
        )
        rows = conn.execute("SELECT run_id, seq, refs_json, payload_json FROM event").fetchall()
        drop: list[tuple[str, int]] = []
        for run_id, seq, refs_json, payload_json in rows:
            refs = _object(refs_json)
            payload = _object(payload_json)
            if not _event_visible(refs, payload, company_id, other_companies, cargos, trucks):
                drop.append((str(run_id), int(seq)))
        conn.executemany("DELETE FROM event WHERE run_id = ? AND seq = ?", drop)
        conn.commit()
    finally:
        conn.close()


def _event_visible(
    refs: dict[str, Any],
    payload: dict[str, Any],
    company_id: str,
    others: set[str],
    cargos: set[str],
    trucks: set[str],
) -> bool:
    cargo = _text_id(refs, payload, "cargo_id")
    truck = _text_id(refs, payload, "truck_id")
    if cargo is not None and cargo not in cargos:
        return False
    if truck is not None and truck not in trucks:
        return False
    mentioned = _strings(refs) | _strings(payload)
    if not (mentioned & others):
        return True
    return company_id in mentioned or cargo in cargos or truck in trucks


def _text_id(refs: dict[str, Any], payload: dict[str, Any], key: str) -> str | None:
    for source in (refs, payload):
        value = source.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _strings(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, str):
        found.add(value)
    elif isinstance(value, dict):
        for item in value.values():
            found |= _strings(item)
    elif isinstance(value, list):
        for item in value:
            found |= _strings(item)
    return found


def _object(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _restrict_settings(directory: Path, company_id: str, side: str) -> None:
    drop = "carrier_algorithms.json" if side == "forwarder" else "forwarder_algorithms.json"
    keep = "forwarder_algorithms.json" if side == "forwarder" else "carrier_algorithms.json"
    (directory / drop).unlink(missing_ok=True)
    companies_path = directory / "company_settings.json"
    if companies_path.is_file():
        payload = _read_object(companies_path)
        if payload is not None:
            own = payload.get(company_id)
            _write_json(companies_path, {} if own is None else {company_id: own})
    _restrict_scheme(directory / keep, company_id)


def _restrict_scheme(path: Path, company_id: str) -> None:
    if not path.is_file():
        return
    payload = _read_object(path)
    if payload is None:
        return
    companies = payload.get("companies")
    own = companies.get(company_id) if isinstance(companies, dict) else None
    kept: dict[str, Any] = {} if own is None else {company_id: own}
    _write_json(path, {"default": payload.get("default"), "companies": kept})


def _read_object(path: Path) -> dict[str, Any] | None:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _drop_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)
