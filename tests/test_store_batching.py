"""SQLite: WAL и пакетная фиксация. Данные видны другому соединению после flush, а не после каждой записи."""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from tksim.rates.snapshot import open_default_provider
from tksim.scenario import Scenario
from tksim.sim.runner import WorldSim
from tksim.web.__main__ import dashboard_db
from tksim.web.app import create_app
from tksim.world.engine import WorldEngine

FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"


def _count(path: Path, table: str) -> int:
    other = sqlite3.connect(path)
    try:
        return other.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        other.close()


def _assign(engine: WorldEngine) -> None:
    start = engine.clock.now
    assert engine.assign(
        "ТК1-1",
        "C1",
        origin="msk",
        dest="kzn",
        window_from=start + timedelta(hours=1),
        window_to=start + timedelta(hours=9),
    ).ok


def test_store_uses_wal_with_normal_sync(engine: WorldEngine) -> None:
    mode = engine.store.conn.execute("PRAGMA journal_mode").fetchone()[0]
    sync = engine.store.conn.execute("PRAGMA synchronous").fetchone()[0]
    assert mode == "wal"
    assert sync == 1


def test_new_world_is_on_disk_for_another_connection(engine: WorldEngine, tmp_path: Path) -> None:
    path = tmp_path / "sim.sqlite"
    assert _count(path, "run") == 1
    assert _count(path, "truck_snapshot") == len(engine.trucks)
    assert _count(path, "event") == 1


def test_writes_wait_for_flush_and_flush_makes_them_visible(engine: WorldEngine, tmp_path: Path) -> None:
    path = tmp_path / "sim.sqlite"
    events_before = _count(path, "event")
    _assign(engine)
    assert len(engine.store.bindings(engine.run_id)) == 1
    assert _count(path, "binding") == 0
    assert _count(path, "event") == events_before
    engine.flush()
    assert _count(path, "binding") == 1
    assert _count(path, "event") == events_before + 1


def test_close_keeps_unflushed_writes(scenario: Scenario, tmp_path: Path) -> None:
    path = tmp_path / "closed.sqlite"
    world = WorldEngine(scenario, seed=7, db_path=path)
    _assign(world)
    world.close()
    assert _count(path, "binding") == 1


def test_engine_step_flushes(engine: WorldEngine, tmp_path: Path) -> None:
    _assign(engine)
    assert engine.step()
    assert _count(tmp_path / "sim.sqlite", "binding") == 1
    assert _count(tmp_path / "sim.sqlite", "event") == len(engine.store.events(engine.run_id))


def test_pause_flushes_pending_events(engine: WorldEngine, tmp_path: Path) -> None:
    _assign(engine)
    engine.pause()
    assert _count(tmp_path / "sim.sqlite", "binding") == 1
    assert _count(tmp_path / "sim.sqlite", "event") == len(engine.store.events(engine.run_id))


def test_sim_run_is_fully_visible_to_another_connection(scenario: Scenario, tmp_path: Path) -> None:
    path = tmp_path / "run.sqlite"
    engine = WorldEngine(scenario, seed=4, db_path=path)
    try:
        sim = WorldSim(engine, open_default_provider(tmp_path / "no-snapshot"), seed=4)
        sim.run_until(scenario.clock_start + timedelta(days=2))
        assert _count(path, "event") == len(engine.store.events(engine.run_id)) > 1
        assert _count(path, "ledger_entry") == len(engine.store.ledger(engine.run_id))
        assert _count(path, "binding") == len(engine.store.bindings(engine.run_id))
        sim.tick(5)
        assert _count(path, "event") == len(engine.store.events(engine.run_id))
    finally:
        engine.close()


def test_dashboard_restart_removes_wal_files(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    app = create_app(db_path=dashboard_db(4), seed=4, autostart=False)
    path = Path(app.state.session.db_path)
    with TestClient(app) as client:
        client.app.state.session.tick(10)
        assert path.exists() and Path(f"{path}-wal").exists()
        dashboard_db(4)
        assert not any(Path(f"{path}{suffix}").exists() for suffix in ("", "-wal", "-shm"))
