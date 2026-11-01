"""API дашборда и дневное окно движения для интерполяции на карте."""

import tempfile
from datetime import datetime, time, timedelta, timezone

from fastapi.testclient import TestClient

from tksim.web.__main__ import dashboard_db
from tksim.web.app import create_app
from tksim.world.movement import movement_elapsed_seconds

START = "2026-11-02T06:00:00+03:00"

MSK = timezone(timedelta(hours=3))
NIGHT_START = time(22, 0)
NIGHT_END = time(6, 0)


def _elapsed(start: datetime, end: datetime) -> float:
    return movement_elapsed_seconds(start, end, night_start=NIGHT_START, night_end=NIGHT_END)


def test_daytime_window_skips_night():
    day_start = datetime(2026, 11, 2, 6, 0, tzinfo=MSK)
    day_end = datetime(2026, 11, 2, 22, 0, tzinfo=MSK)
    assert _elapsed(day_start, day_end) == 16 * 3600
    assert _elapsed(day_end, datetime(2026, 11, 3, 6, 0, tzinfo=MSK)) == 0
    assert _elapsed(datetime(2026, 11, 2, 21, 0, tzinfo=MSK), datetime(2026, 11, 3, 8, 0, tzinfo=MSK)) == 3 * 3600


def test_second_launch_starts_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    first = create_app(db_path=dashboard_db(4), seed=4, autostart=False)
    with TestClient(first) as client:
        client.app.state.session.tick(10)
        moved = client.get("/api/state").json()["clock"]["sim_now"]
    assert moved != START
    second = create_app(db_path=dashboard_db(4), seed=4, autostart=False)
    with TestClient(second) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/state").json()["clock"]["sim_now"] == START


def test_state_lists_world(tmp_path):
    from tksim.rates.snapshot import open_default_provider, rates_status

    expected = rates_status(open_default_provider())
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"ok": True}
        page = client.get("/")
        assert page.status_code == 200
        assert 'id="map"' in page.text
        state = client.get("/api/state").json()
        assert state["bus_mode"] == "local"
        assert state["rates"] == expected["kind"]
        assert state["rates_label"] == expected["label"]
        assert state["rates_captured_on"] == expected["captured_on"]
        assert 'id="bus-label"' in page.text
        assert "rates_label" in client.get("/static/app.js").text
        assert state["clock"]["accel"] == 600
        assert len(state["cities"]) == 10
        assert len(state["companies"]) == 10
        assert len(state["trucks"]) == 25
        assert sum(company["counts"]["trucks"] for company in state["companies"]) == 25
        for truck in state["trucks"]:
            assert "lat" not in truck
            for segment in truck["segments"]:
                assert "lat" not in segment


def test_speed_presets_and_pause_freeze_clock(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        ok = client.post("/api/sim/speed", json={"accel": 3600})
        assert ok.status_code == 200
        assert ok.json()["accel"] == 3600
        rejected = client.post("/api/sim/speed", json={"accel": 999})
        assert rejected.status_code == 422
        before = client.get("/api/state").json()["clock"]["sim_now"]
        assert client.post("/api/sim/pause").json()["paused"] is True
        client.app.state.session.tick(30)
        assert client.get("/api/state").json()["clock"]["sim_now"] == before
        assert client.post("/api/sim/resume").json()["paused"] is False
        client.app.state.session.tick(1)
        assert client.get("/api/state").json()["clock"]["sim_now"] != before
        clock_rows = client.get("/api/events", params={"type": "clock", "company": "ТК1"}).json()
        assert any(row["title"] == "Пауза" for row in clock_rows)


def test_fast_tick_fills_journal_and_sse_opens(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        events = client.get("/api/events", params={"type": "cargo", "limit": 50}).json()
        assert events
        assert events[0]["type"] == "cargo"
        state = client.get("/api/state").json()
        assert state["cargos"]
        with client.stream("GET", "/api/stream") as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            chunk = ""
            for piece in response.iter_text():
                chunk += piece
                if "\n\n" in chunk:
                    break
        assert "sim_now" in chunk
        assert chunk.startswith("data: ")


def test_dialogs_and_cargo_card(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        assert client.get("/api/dialogs/missing").status_code == 404
        assert client.get("/api/cargos/missing").status_code == 404
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        state = client.get("/api/state").json()
        assert isinstance(state["dialogs_seq"], int)
        assert state["dialogs_seq"] > 0
        dialogs = client.get("/api/dialogs").json()
        assert dialogs
        head = dialogs[0]
        assert head["forwarder_id"] and head["carrier_id"] and head["cargo_id"]
        assert head["status"] in {"открыт", "закрыт"}
        assert head["bus"] == "local"
        assert head["sim_at"]
        own = client.get("/api/dialogs", params={"company": head["carrier_id"]}).json()
        assert own and all(head["carrier_id"] in {row["forwarder_id"], row["carrier_id"]} for row in own)
        same_cargo = client.get("/api/dialogs", params={"cargo": head["cargo_id"]}).json()
        assert same_cargo and all(row["cargo_id"] == head["cargo_id"] for row in same_cargo)
        detail = client.get(f"/api/dialogs/{head['id']}").json()
        assert detail["messages"]
        message = detail["messages"][0]
        assert "ETK/1" not in message["text"]
        assert message["text"]
        assert message["envelope"]["type"]
        card = client.get(f"/api/cargos/{head['cargo_id']}").json()
        assert card["visibility"]
        assert "ladder" not in card
        assert any(row["id"] == head["id"] for row in card["dialogs"])
        assert card["events"]
        bumps = [
            row
            for row in client.get("/api/events", params={"type": "cargo", "limit": 500}).json()
            if "previous_price_rub" in row["detail"]
        ]
        assert bumps
        assert bumps[0]["detail"]["price_rub"] > bumps[0]["detail"]["previous_price_rub"]
        assert "ставка" in bumps[0]["title"] and "→" in bumps[0]["title"]
        raised = client.get(f"/api/cargos/{bumps[0]['detail']['cargo_id']}").json()
        assert any("previous_price_rub" in event["detail"] for event in raised["events"])
