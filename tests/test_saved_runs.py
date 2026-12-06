"""Прогон от двух недель сохраняется при сбросе и перезапуске. Короче — нет.

Длительность — часы симуляции, не настенные. Архив — отдельный файл, не живая база.
"""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.ledger import daily_fixed_rub
from tksim.rates.snapshot import open_default_provider
from tksim.scenario import load_scenario
from tksim.sim.runner import WorldSim
from tksim.web.__main__ import dashboard_db
from tksim.web.app import create_app
from tksim.web.archive import RunArchive, long_enough, salvage_live, sim_elapsed
from tksim.world.clock import MSK
from tksim.world.engine import WorldEngine

START = datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
TWO_WEEKS = START + timedelta(days=14)
STILL_SHORT = datetime(2026, 11, 15, 18, 0, tzinfo=MSK)
META = {"id", "name", "kind", "companies", "cities", "fleet_pending"}


def test_two_weeks_are_fourteen_simulation_days() -> None:
    """Ровно 14 суток часов рейса сохраняются. Конец 15 ноября ещё короче. Настенные часы в расчёт не входят."""
    assert sim_elapsed(START, TWO_WEEKS) == timedelta(days=14)
    assert long_enough(START, TWO_WEEKS)
    assert not long_enough(START, STILL_SHORT)
    assert sim_elapsed(START, STILL_SHORT) == timedelta(days=13, hours=10)
    assert not long_enough(START, TWO_WEEKS - timedelta(seconds=1))


def test_archive_is_not_the_live_database(tmp_path: Path) -> None:
    live = tmp_path / "live.sqlite"
    archive = tmp_path / "saved_runs.sqlite"
    with pytest.raises(ValueError, match="живой базы"):
        create_app(db_path=live, archive_path=live, seed=4, autostart=False)
    app = create_app(db_path=live, archive_path=archive, seed=4, autostart=False)
    session = app.state.session
    try:
        assert session.archive_path.resolve() != session.db_path.resolve()
        stored = session.engine.store.run(session.engine.run_id)
        assert stored["rates_kind"] in {"demo", "average_prices", "gap"}
        assert stored["rates_label"]
    finally:
        session.close()


def test_short_reset_is_not_saved_and_two_weeks_are(tmp_path: Path) -> None:
    archive = tmp_path / "saved_runs.sqlite"
    app = create_app(db_path=tmp_path / "live.sqlite", archive_path=archive, seed=4, autostart=False)
    day = daily_fixed_rub(600_000, 2026, 11)
    with TestClient(app) as client:
        session = client.app.state.session
        session.engine.clock.jump_to(STILL_SHORT)
        fresh = client.post("/api/sim/reset").json()
        assert fresh["clock"]["sim_now"] == START.isoformat()
        assert RunArchive(archive).list_summaries() == []
        session.engine.clock.jump_to(TWO_WEEKS)
        client.post("/api/sim/reset")
        assert client.get("/api/state").json()["clock"]["sim_now"] == START.isoformat()
        assert [row["title"] for row in client.get("/api/events", params={"limit": 20}).json()] == ["Сброс прогона"]
    saved = RunArchive(archive).list_summaries()
    assert len(saved) == 1
    assert saved[0]["sim_start"] == START.isoformat()
    assert saved[0]["sim_end"] == TWO_WEEKS.isoformat()
    assert saved[0]["elapsed_seconds"] == 14 * 24 * 3600
    assert saved[0]["log_source"] == "journal"
    assert saved[0]["seed"] == 4
    by_id = {row["id"]: row["earned_rub"] for row in saved[0]["companies"]}
    assert by_id["ТК1"] == -14 * day
    assert by_id["Эксп1"] == -14 * day
    full = RunArchive(archive).get(saved[0]["id"])
    assert full is not None
    assert full["settings"]["system"]["cargo"]["expire_days"] == 7
    assert {row["id"] for row in full["settings"]["companies"]} == {"Эксп1", "Эксп2", "Эксп3", "ТК1", "ТК2", "ТК3"}
    assert archive.resolve() != (tmp_path / "live.sqlite").resolve()
    # Живая база после сброса — новый прогон, архивная запись в ней не лежит.
    live = sqlite3.connect(tmp_path / "live.sqlite")
    try:
        assert live.execute("SELECT instance_id FROM run").fetchone()[0] != saved[0]["id"]
    finally:
        live.close()


def test_compare_shows_finance_and_the_setting_that_changed(tmp_path: Path) -> None:
    archive = tmp_path / "saved_runs.sqlite"
    app = create_app(db_path=tmp_path / "live.sqlite", archive_path=archive, seed=4, autostart=False)
    with TestClient(app) as client:
        _set_fixed(client, "ТК1", 300_000)
        client.app.state.session.engine.clock.jump_to(TWO_WEEKS)
        client.post("/api/sim/reset")
        _set_fixed(client, "ТК1", 900_000)
        client.app.state.session.engine.clock.jump_to(TWO_WEEKS)
        client.post("/api/sim/reset")
        page = client.get("/runs")
        assert page.status_code == 200
        assert page.headers["cache-control"] == "no-cache"
        assert "Сохранённые прогоны" in page.text
        assert 'id="compare"' in page.text
        assert "/api/runs/compare" in client.get("/static/runs.js").text
        rows = client.get("/api/runs").json()
        assert len(rows) == 2
        assert client.get("/api/runs/compare", params={"id": rows[0]["id"]}).status_code == 422
        assert client.get(f"/api/runs/{rows[0]['id']}x").status_code == 404
        compared = client.get("/api/runs/compare", params=[("id", rows[0]["id"]), ("id", rows[1]["id"])]).json()
        diff = next(item for item in compared["diffs"] if item["path"] == "fixed_cost_rub_per_month")
        assert diff["company_id"] == "ТК1"
        assert set(diff["values"].values()) == {300_000, 900_000}
        earned = {
            run["id"]: next(company["earned_rub"] for company in run["companies"] if company["id"] == "ТК1")
            for run in compared["runs"]
        }
        assert earned[rows[0]["id"]] != earned[rows[1]["id"]]
        assert -14 * daily_fixed_rub(300_000, 2026, 11) in earned.values()
        assert -14 * daily_fixed_rub(900_000, 2026, 11) in earned.values()
        detail = client.get(f"/api/runs/{rows[0]['id']}").json()
        assert detail["log_source"] == "journal"
        assert "journal" in detail
        # Короткий хвост после второго сброса архив не затирает.
        assert len(RunArchive(archive).list_summaries()) == 2


def test_stopping_the_process_saves_a_two_week_run(tmp_path: Path) -> None:
    archive = tmp_path / "saved_runs.sqlite"
    live = tmp_path / "live.sqlite"
    app = create_app(db_path=live, archive_path=archive, seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.engine.clock.jump_to(TWO_WEEKS)
    saved = RunArchive(archive).list_summaries()
    assert len(saved) == 1
    assert saved[0]["log_source"] == "journal"
    # Повторное закрытие и чтение живой базы не заводят вторую копию.
    assert salvage_live(live, archive) is None
    assert len(RunArchive(archive).list_summaries()) == 1
    assert RunArchive(archive).get(saved[0]["id"])["log_source"] == "journal"


def test_killed_process_is_salvaged_without_touching_the_archive_file_as_live(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    live = tmp_path / "tksim-4.sqlite"
    scenario = load_scenario()
    engine = WorldEngine(scenario, seed=4, db_path=live)
    sim = WorldSim(engine, open_default_provider(tmp_path / "no-snapshot"), seed=4)
    engine.clock.jump_to(TWO_WEEKS)
    earned = sim.earned_profit("ТК1")
    engine.flush()
    row = engine.store.run(engine.run_id)
    assert row["sim_now"] == TWO_WEEKS.isoformat()
    assert isinstance(row["instance_id"], str) and row["instance_id"]
    engine.close()
    short = tmp_path / "short.sqlite"
    short_engine = WorldEngine(scenario, seed=4, db_path=short)
    short_engine.clock.jump_to(STILL_SHORT)
    short_engine.close()
    assert salvage_live(short, tmp_path / "saved_runs.sqlite") is None
    assert not (tmp_path / "saved_runs.sqlite").exists()
    archived = dashboard_db(4)
    assert archived == live
    assert not live.exists()
    assert not Path(f"{live}-wal").exists()
    saved = RunArchive(tmp_path / "saved_runs.sqlite").list_summaries()
    assert len(saved) == 1
    assert saved[0]["log_source"] == "engine"
    assert saved[0]["elapsed_seconds"] == 14 * 24 * 3600
    assert next(company["earned_rub"] for company in saved[0]["companies"] if company["id"] == "ТК1") == earned
    assert (tmp_path / "saved_runs.sqlite").resolve() != live.resolve()
    detail = RunArchive(tmp_path / "saved_runs.sqlite").get(saved[0]["id"])
    assert detail is not None
    assert detail["model_enabled"] is False
    assert detail["settings"]["system"]["cargo"]["expire_days"] == 7
    carrier = next(company for company in detail["settings"]["companies"] if company["id"] == "ТК1")
    assert carrier["settings"]["fleet_size"] == 5
    assert carrier["settings"]["fixed_cost_rub_per_month"] == 600_000


def test_salvage_settings_paths_stay_inside_the_test_directory(tmp_path: Path) -> None:
    """Восстановление берёт пути из модулей настроек, не из псевдонимов session."""
    from tksim.web.algorithm import algorithm_path
    from tksim.web.company_settings import company_settings_path
    from tksim.web.settings import system_settings_path

    assert system_settings_path() == tmp_path / "system_settings.json"
    assert company_settings_path() == tmp_path / "company_settings.json"
    assert algorithm_path() == tmp_path / "carrier_algorithms.json"


def test_salvage_keeps_the_rates_written_at_start(tmp_path: Path, monkeypatch) -> None:
    live = tmp_path / "live.sqlite"
    engine = WorldEngine(load_scenario(), seed=4, db_path=live)
    engine.store.note_rates(
        engine.run_id,
        kind="average_prices",
        label="снимок ATI 1999-01-01",
        captured_on="1999-01-01",
    )
    engine.clock.jump_to(TWO_WEEKS)
    engine.close()

    def current_snapshot() -> None:
        raise AssertionError("восстановление не должно открывать текущий снимок ставок")

    monkeypatch.setattr("tksim.rates.snapshot.open_default_provider", current_snapshot)
    saved_id = salvage_live(live, tmp_path / "saved_runs.sqlite")
    assert saved_id
    detail = RunArchive(tmp_path / "saved_runs.sqlite").get(saved_id)
    assert detail is not None
    assert detail["rates_label"] == "снимок ATI 1999-01-01"
    assert detail["rates_captured_on"] == "1999-01-01"
    assert detail["settings"]["rates"]["label"] == "снимок ATI 1999-01-01"


def test_old_schema_is_migrated_and_not_discarded(tmp_path: Path) -> None:
    live = tmp_path / "old.sqlite"
    conn = sqlite3.connect(live)
    conn.execute(
        """
        CREATE TABLE run (
            id TEXT PRIMARY KEY,
            seed INTEGER NOT NULL,
            scenario_hash TEXT NOT NULL,
            sim_start TEXT NOT NULL,
            accel INTEGER NOT NULL,
            bus_mode TEXT NOT NULL,
            state TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO run (id, seed, scenario_hash, sim_start, accel, bus_mode, state) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("run-4", 4, "old", START.isoformat(), 60, "local", "running"),
    )
    conn.execute(
        """
        CREATE TABLE event (
            run_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            sim_at TEXT NOT NULL,
            type TEXT NOT NULL,
            refs_json TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY (run_id, seq)
        )
        """
    )
    conn.execute(
        "INSERT INTO event (run_id, seq, sim_at, type, refs_json, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
        ("run-4", 1, TWO_WEEKS.isoformat(), "run_started", "{}", "{}"),
    )
    conn.commit()
    conn.close()
    saved_id = salvage_live(live, tmp_path / "saved_runs.sqlite")
    assert saved_id
    assert live.is_file()
    detail = RunArchive(tmp_path / "saved_runs.sqlite").get(saved_id)
    assert detail is not None
    assert detail["elapsed_seconds"] == 14 * 24 * 3600
    assert detail["rates_label"] == "ставки прогона не записаны"


def test_corrupt_live_database_is_not_deleted(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    live = tmp_path / "tksim-4.sqlite"
    live.write_bytes(b"this is not sqlite")
    with pytest.raises(sqlite3.DatabaseError):
        dashboard_db(4)
    assert live.read_bytes() == b"this is not sqlite"


def test_failed_archive_keeps_the_live_database(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    live = tmp_path / "tksim-4.sqlite"
    engine = WorldEngine(load_scenario(), seed=4, db_path=live)
    engine.clock.jump_to(TWO_WEEKS)
    engine.close()
    (tmp_path / "saved_runs.sqlite").mkdir()
    with pytest.raises(sqlite3.Error):
        dashboard_db(4)
    assert live.is_file()


def _set_fixed(client: TestClient, company_id: str, amount: int) -> None:
    body = client.get(f"/api/companies/{company_id}/settings").json()
    payload = {key: value for key, value in body.items() if key not in META}
    payload["fixed_cost_rub_per_month"] = amount
    response = client.post(f"/api/companies/{company_id}/settings", json=payload)
    assert response.status_code == 200, response.text
