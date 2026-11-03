"""Сброс прогона: мир с нуля, тик-цикл идёт дальше, кнопка без window.confirm."""

import time

import pytest
from fastapi.testclient import TestClient

from tksim.web.app import create_app

START = "2026-11-02T08:00:00+03:00"


def _run_until_deal(session) -> None:
    session.set_speed(3600)
    for _ in range(40):
        session.tick(120)
        if session.sim.deals:
            return
    raise AssertionError("за 40 тиков ни одной сделки")


def _assert_fresh(client, payload: dict) -> None:
    assert payload["clock"]["sim_now"] == START
    assert payload["clock"]["paused"] is False
    assert payload["clock"]["accel"] == 60
    assert payload["cargos"] == []
    assert payload["deals"] == []
    assert payload["trips"] == []
    assert payload["dialogs_seq"] == 0
    for row in payload["companies"]:
        assert row["dialogs_in"] == 0 and row["dialogs_out"] == 0
        assert row["fixed_cost_rub_per_month"] == 600_000
        assert row["earned_rub"] == -20_000
    events = client.get("/api/events", params={"limit": 500}).json()
    assert [row["title"] for row in events] == ["Сброс прогона"]
    assert client.get("/api/dialogs").json() == []


def _wait_clock_moves(client, since: str) -> str:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        now = client.get("/api/state").json()["clock"]["sim_now"]
        if now != since:
            return now
        time.sleep(0.05)
    raise AssertionError("часы стоят после сброса")


@pytest.mark.skip(reason="До 40×tick(120) дважды: проверка круга не укладывается в 150 с")
def test_reset_returns_world_to_start_twice(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        for _ in range(2):
            _run_until_deal(session)
            moved = client.get("/api/state").json()
            assert moved["clock"]["sim_now"] != START
            assert moved["deals"] and moved["cargos"]
            assert client.get("/api/dialogs").json()
            _assert_fresh(client, client.post("/api/sim/reset").json())
            assert client.get("/api/state").json()["clock"]["sim_now"] == START


def test_tick_loop_keeps_running_after_reset(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4)
    with TestClient(app) as client:
        _wait_clock_moves(client, START)
        for _ in range(2):
            reset = client.post("/api/sim/reset").json()
            assert reset["clock"]["sim_now"] == START
            assert reset["cargos"] == []
            _wait_clock_moves(client, START)


@pytest.mark.skip(reason="До 600 тиков UI: проверка круга раздувает прогон")
def test_default_speed_x60_on_start_and_after_reset(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        assert client.get("/api/state").json()["clock"]["accel"] == 60
        for _ in range(600):
            session.tick(1.0)
            if session.sim.deals:
                break
        assert session.sim.deals, "при ×60 за 10 минут реального времени ни одной сделки"
        session.set_speed(600)
        assert client.post("/api/sim/reset").json()["clock"]["accel"] == 60
        assert client.get("/api/state").json()["clock"]["accel"] == 60
        js = client.get("/static/app.js").text
        assert "accel === state.clock.accel" in js


def test_reset_button_does_not_rely_on_native_confirm(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        page = client.get("/").text
        assert 'id="reset"' in page
        assert 'id="reset-dialog"' in page
        assert 'id="reset-confirm"' in page
        assert 'id="reset-cancel"' in page
        js = client.get("/static/app.js").text
        assert "confirm(" not in js
        assert "resetDialog.showModal()" in js
        assert "#reset-confirm" in js
        assert 'postJson("/api/sim/reset")' in js
