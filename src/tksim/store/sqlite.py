"""Один писатель, журнал прогона. Схема фазы 0."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from tksim.world.clock import ensure_msk

SCHEMA = """
CREATE TABLE IF NOT EXISTS run (
    id TEXT PRIMARY KEY,
    seed INTEGER NOT NULL,
    scenario_hash TEXT NOT NULL,
    sim_start TEXT NOT NULL,
    accel INTEGER NOT NULL,
    bus_mode TEXT NOT NULL,
    state TEXT NOT NULL,
    -- Часы симуляции на последнем flush: по ним следующий запуск меряет длительность оборванного прогона.
    sim_now TEXT,
    -- Идентификатор экземпляра прогона. У одного seed run.id один и тот же, архив различает прогоны по этому полю.
    instance_id TEXT,
    -- Снимок ставок, с которым прогон открылся. Восстановление не подменяет его более поздним файлом.
    rates_kind TEXT,
    rates_label TEXT,
    rates_captured_on TEXT
);

CREATE TABLE IF NOT EXISTS event (
    run_id TEXT NOT NULL REFERENCES run(id),
    seq INTEGER NOT NULL,
    sim_at TEXT NOT NULL,
    type TEXT NOT NULL,
    refs_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS truck_snapshot (
    run_id TEXT NOT NULL REFERENCES run(id),
    truck_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    state TEXT NOT NULL,
    city_code TEXT NOT NULL,
    city_id INTEGER NOT NULL,
    parked INTEGER NOT NULL,
    cargo_id TEXT,
    hold_cargo_id TEXT,
    PRIMARY KEY (run_id, truck_id)
);

CREATE TABLE IF NOT EXISTS binding (
    run_id TEXT NOT NULL REFERENCES run(id),
    truck_id TEXT NOT NULL,
    cargo_id TEXT NOT NULL,
    origin TEXT NOT NULL,
    dest TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    PRIMARY KEY (run_id, truck_id, cargo_id)
);

CREATE TABLE IF NOT EXISTS ledger_entry (
    run_id TEXT NOT NULL REFERENCES run(id),
    entry_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    deal_id TEXT NOT NULL,
    cargo_id TEXT NOT NULL,
    role TEXT NOT NULL,
    revenue_rub INTEGER NOT NULL,
    cost_rub INTEGER NOT NULL,
    profit_rub INTEGER NOT NULL,
    cost_kind TEXT NOT NULL,
    sim_at TEXT NOT NULL,
    PRIMARY KEY (run_id, entry_id)
);
"""


@dataclass(frozen=True, slots=True)
class StoredEvent:
    seq: int
    sim_at: datetime
    type: str
    refs: dict[str, Any]
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class StoredBinding:
    truck_id: str
    cargo_id: str
    origin: str
    dest: str
    start_at: datetime
    end_at: datetime


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        # Дашборд пишет из цикла и из обработчиков запроса. Сериализация — на вызывающем.
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        # WAL + NORMAL: коммит не ждёт fsync. Падение процесса данные не теряет,
        # падение ОС может потерять последние коммиты, но не портит файл.
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.executescript(SCHEMA)
        self._migrate_run()

    def _migrate_run(self) -> None:
        """База прежней схемы получает часы, экземпляр и источник ставок. Повтор ничего не меняет."""
        migrate_run_columns(self.conn)

    def note_rates(self, run_id: str, *, kind: str, label: str, captured_on: str | None) -> None:
        """Запомнить источник ставок, открытый при старте этого прогона."""
        self.conn.execute(
            "UPDATE run SET rates_kind = ?, rates_label = ?, rates_captured_on = ? WHERE id = ?",
            (kind, label, captured_on, run_id),
        )
        self.conn.commit()

    def flush(self) -> None:
        """Записи event/truck/binding/ledger копятся в одной транзакции до этого вызова."""
        self.conn.commit()

    def close(self) -> None:
        self.flush()
        self.conn.close()

    def create_run(
        self,
        *,
        run_id: str,
        seed: int,
        scenario_hash: str,
        sim_start: datetime,
        accel: int,
        bus_mode: str,
    ) -> str:
        token = uuid.uuid4().hex
        stamped = _dump(sim_start)
        self.conn.execute(
            """
            INSERT INTO run (
                id, seed, scenario_hash, sim_start, accel, bus_mode, state, sim_now, instance_id
            ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)
            """,
            (run_id, seed, scenario_hash, stamped, accel, bus_mode, stamped, token),
        )
        self.conn.commit()
        return token

    def note_sim_now(self, run_id: str, sim_now: datetime) -> None:
        """Запомнить часы симуляции. Коммит — у ``flush``: вместе с событиями этого шага."""
        self.conn.execute(
            "UPDATE run SET sim_now = ? WHERE id = ?",
            (_dump(sim_now), run_id),
        )

    def update_run(self, run_id: str, *, accel: int, state: str) -> None:
        self.conn.execute(
            "UPDATE run SET accel = ?, state = ? WHERE id = ?",
            (accel, state, run_id),
        )
        self.conn.commit()

    def append_event(
        self,
        run_id: str,
        seq: int,
        sim_at: datetime,
        event_type: str,
        refs: dict[str, Any],
        payload: dict[str, Any],
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO event (run_id, seq, sim_at, type, refs_json, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                seq,
                _dump(sim_at),
                event_type,
                _json(refs),
                _json(payload),
            ),
        )

    def save_truck(
        self,
        run_id: str,
        *,
        truck_id: str,
        company_id: str,
        state: str,
        city_code: str,
        city_id: int,
        parked: bool,
        cargo_id: str | None,
        hold_cargo_id: str | None,
        bindings: list[tuple[str, str, str, datetime, datetime]],
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO truck_snapshot (
                run_id, truck_id, company_id, state, city_code, city_id,
                parked, cargo_id, hold_cargo_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, truck_id) DO UPDATE SET
                state = excluded.state,
                city_code = excluded.city_code,
                city_id = excluded.city_id,
                parked = excluded.parked,
                cargo_id = excluded.cargo_id,
                hold_cargo_id = excluded.hold_cargo_id
            """,
            (
                run_id,
                truck_id,
                company_id,
                state,
                city_code,
                city_id,
                1 if parked else 0,
                cargo_id,
                hold_cargo_id,
            ),
        )
        self.conn.execute(
            "DELETE FROM binding WHERE run_id = ? AND truck_id = ?",
            (run_id, truck_id),
        )
        self.conn.executemany(
            """
            INSERT INTO binding (
                run_id, truck_id, cargo_id, origin, dest, start_at, end_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (run_id, truck_id, cargo_id, origin, dest, _dump(start), _dump(end))
                for cargo_id, origin, dest, start, end in bindings
            ],
        )

    def events(self, run_id: str) -> list[StoredEvent]:
        rows = self.conn.execute(
            """
            SELECT seq, sim_at, type, refs_json, payload_json
            FROM event WHERE run_id = ? ORDER BY seq
            """,
            (run_id,),
        ).fetchall()
        return [
            StoredEvent(
                seq=row["seq"],
                sim_at=_load(row["sim_at"]),
                type=row["type"],
                refs=json.loads(row["refs_json"]),
                payload=json.loads(row["payload_json"]),
            )
            for row in rows
        ]

    def bindings(self, run_id: str) -> list[StoredBinding]:
        rows = self.conn.execute(
            """
            SELECT truck_id, cargo_id, origin, dest, start_at, end_at
            FROM binding WHERE run_id = ? ORDER BY truck_id, start_at
            """,
            (run_id,),
        ).fetchall()
        return [
            StoredBinding(
                truck_id=row["truck_id"],
                cargo_id=row["cargo_id"],
                origin=row["origin"],
                dest=row["dest"],
                start_at=_load(row["start_at"]),
                end_at=_load(row["end_at"]),
            )
            for row in rows
        ]

    def append_ledger(
        self,
        run_id: str,
        *,
        entry_id: str,
        company_id: str,
        deal_id: str,
        cargo_id: str,
        role: str,
        revenue_rub: int,
        cost_rub: int,
        profit_rub: int,
        cost_kind: str,
        sim_at: datetime,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO ledger_entry (
                run_id, entry_id, company_id, deal_id, cargo_id, role,
                revenue_rub, cost_rub, profit_rub, cost_kind, sim_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                entry_id,
                company_id,
                deal_id,
                cargo_id,
                role,
                revenue_rub,
                cost_rub,
                profit_rub,
                cost_kind,
                _dump(sim_at),
            ),
        )

    def delete_truck(self, run_id: str, truck_id: str) -> None:
        self.conn.execute(
            "DELETE FROM binding WHERE run_id = ? AND truck_id = ?",
            (run_id, truck_id),
        )
        self.conn.execute(
            "DELETE FROM truck_snapshot WHERE run_id = ? AND truck_id = ?",
            (run_id, truck_id),
        )

    def ledger(self, run_id: str, *, company_id: str | None = None) -> list[dict[str, Any]]:
        if company_id:
            rows = self.conn.execute(
                """
                SELECT entry_id, company_id, deal_id, cargo_id, role,
                       revenue_rub, cost_rub, profit_rub, cost_kind, sim_at
                FROM ledger_entry
                WHERE run_id = ? AND company_id = ?
                ORDER BY sim_at, entry_id
                """,
                (run_id, company_id),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT entry_id, company_id, deal_id, cargo_id, role,
                       revenue_rub, cost_rub, profit_rub, cost_kind, sim_at
                FROM ledger_entry
                WHERE run_id = ?
                ORDER BY sim_at, entry_id
                """,
                (run_id,),
            ).fetchall()
        return [
            {
                "entry_id": row["entry_id"],
                "company_id": row["company_id"],
                "deal_id": row["deal_id"],
                "cargo_id": row["cargo_id"],
                "role": row["role"],
                "revenue_rub": row["revenue_rub"],
                "cost_rub": row["cost_rub"],
                "profit_rub": row["profit_rub"],
                "cost_kind": row["cost_kind"],
                "sim_at": _load(row["sim_at"]).isoformat(),
            }
            for row in rows
        ]

    def run(self, run_id: str) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return row


def migrate_run_columns(conn: sqlite3.Connection) -> None:
    """Добавить поля прогона, которых не было в прежней схеме. Повтор ничего не меняет."""
    have = {row[1] for row in conn.execute("PRAGMA table_info(run)")}
    if not have:
        return
    for column in ("sim_now", "instance_id", "rates_kind", "rates_label", "rates_captured_on"):
        if column not in have:
            conn.execute(f"ALTER TABLE run ADD COLUMN {column} TEXT")
    conn.commit()


def _dump(moment: datetime) -> str:
    return ensure_msk(moment).isoformat()


def _load(value: str) -> datetime:
    return ensure_msk(datetime.fromisoformat(value))


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
