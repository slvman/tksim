"""Архив прогона: журнал SQLite и настройки, которые его породили.

Формат 1 — каталог:

- ``manifest.json`` — срок, зерно, итоги компаний, список комментариев;
- ``log.sqlite`` — события, рейсы, проводки;
- копии json настроек, если они были (``system_settings.json``,
  ``company_settings.json``, ``carrier_algorithms.json``, ``forwarder_algorithms.json``);
- ``comments.json`` — те же комментарии, что в манифесте.

Сохранение при перезапуске дашборда сюда не вшито. Его делает сброс прогона,
и только когда календарный срок не короче ``RESTART_MIN_DAYS`` (14). Цикл
улучшения настроек ТК1 пишет месяц и архивирует каждый прогон сам: порог он
не проверяет, календарный месяц длиннее двух недель. Оба пути вызывают
``save_archive``. Поле ``reason`` отличает их: ``restart`` и ``improve``.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Mapping, Sequence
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


def _drop_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)
