"""Редактор настроек: несохранённая правка ставит паузу, модель закрывает сохранение."""

from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.agents.daily import DailyParameterAgent
from tksim.web.app import create_app

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"
RUNNER = Path(__file__).resolve().parent / "settings_edit_hold_ui.js"
META = {"id", "name", "kind", "companies", "cities", "fleet_pending"}


def _app(tmp_path: Path) -> TestClient:
    app = create_app(
        db_path=tmp_path / "web.sqlite",
        seed=4,
        autostart=False,
        settings_path=tmp_path / "system.json",
        company_settings_path=tmp_path / "companies.json",
    )
    return TestClient(app)


def _titles(client: TestClient) -> list[str]:
    rows = client.get("/api/events", params={"type": "clock", "limit": 20}).json()
    return [row["title"] for row in rows]


def test_unsaved_edit_pauses_only_while_held_and_save_restores_a_running_sim(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        assert client.get("/api/state").json()["clock"]["paused"] is False
        assert client.post("/api/sim/editing", json={"held": False}).json()["paused"] is False
        assert _titles(client) == []
        before = client.get("/api/state").json()["clock"]["sim_now"]
        assert client.post("/api/sim/editing", json={"held": True}).json()["paused"] is True
        assert client.post("/api/sim/editing", json={"held": True}).json()["paused"] is True
        client.app.state.session.tick(30)
        assert client.get("/api/state").json()["clock"]["sim_now"] == before
        assert client.post("/api/sim/editing", json={"held": False}).json()["paused"] is False
        client.app.state.session.tick(1)
        assert client.get("/api/state").json()["clock"]["sim_now"] != before
        assert _titles(client) == ["Пуск", "Пауза"]


def test_user_pause_and_step_stay_paused_after_the_edit(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        assert client.post("/api/sim/pause").json()["paused"] is True
        assert client.post("/api/sim/editing", json={"held": True}).json()["paused"] is True
        assert client.post("/api/sim/editing", json={"held": False}).json()["paused"] is True
        assert _titles(client) == ["Пауза"]
        assert client.post("/api/sim/resume").json()["paused"] is False

        assert client.post("/api/sim/editing", json={"held": True}).json()["paused"] is True
        # «Пуск» во время правки хочет ехать, но несохранённые поля держат паузу.
        assert client.post("/api/sim/resume").json()["paused"] is True
        assert client.post("/api/sim/editing", json={"held": False}).json()["paused"] is False

        assert client.post("/api/sim/editing", json={"held": True}).json()["paused"] is True
        assert client.post("/api/sim/pause").json()["paused"] is True
        assert client.post("/api/sim/editing", json={"held": False}).json()["paused"] is True
        assert "Пуск" not in _titles(client)[:1]

        client.post("/api/sim/resume")
        assert client.post("/api/sim/step").json()["clock"]["paused"] is True
        assert client.post("/api/sim/editing", json={"held": True}).json()["paused"] is True
        assert client.post("/api/sim/editing", json={"held": False}).json()["paused"] is True


def test_reset_keeps_the_edit_hold(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        assert client.post("/api/sim/editing", json={"held": True}).json()["paused"] is True
        reset = client.post("/api/sim/reset").json()
        assert reset["clock"]["paused"] is True
        assert client.post("/api/sim/editing", json={"held": False}).json()["paused"] is False


def test_multiple_editors_release_only_their_own_hold_and_ignore_late_requests(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        def editing(editor, sequence, held):
            return client.post("/api/sim/editing", json={
                "editor_id": editor, "sequence": sequence, "held": held,
            }).json()["paused"]

        assert editing("system", 1, True)
        assert editing("company", 1, True)
        assert editing("system", 2, False)
        assert client.post("/api/sim/reset").json()["clock"]["paused"]
        assert not editing("company", 2, False)
        assert not editing("system", 1, True)
        assert not editing("company", 1, True)
        assert editing("company", 4, True)
        assert editing("company", 3, False)
        assert not editing("company", 5, False)


def test_model_page_reports_the_actual_switch(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        for enabled in (True, False, True):
            assert client.post("/api/sim/model", json={"enabled": enabled}).status_code == 200
            assert client.get("/api/model").json()["enabled"] is enabled


class _Hold:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def complete(self, prompt: str) -> str:
        del prompt
        self.started.set()
        assert self.release.wait(30)
        return "не json"


def test_model_rejects_settings_save_until_it_finishes(tmp_path: Path) -> None:
    hold = _Hold()
    with _app(tmp_path) as client:
        session = client.app.state.session
        session.set_model(True)
        session.sim.daily_agent = DailyParameterAgent(hold, timeout_s=60)
        speed = client.get("/api/settings").json()["movement"]["speed_kmh"]
        company = client.get("/api/companies/ТК1/settings").json()
        cost = company["cost_rub_per_km"]
        worker = threading.Thread(target=lambda: session.tick(600), name="daily-call")
        worker.start()
        try:
            assert hold.started.wait(30)
            body = client.get("/api/settings").json()
            body["movement"]["speed_kmh"] = 510
            refused = client.post("/api/settings", json=body)
            assert refused.status_code == 409
            assert "Модель" in refused.json()["detail"]
            assert client.get("/api/settings").json()["movement"]["speed_kmh"] == speed
            company_body = {key: value for key, value in company.items() if key not in META}
            company_body["cost_rub_per_km"] = 90
            refused_company = client.post("/api/companies/ТК1/settings", json=company_body)
            assert refused_company.status_code == 409
            assert client.get("/api/companies/ТК1/settings").json()["cost_rub_per_km"] == cost
            hold.release.set()
            worker.join(40)
            assert not worker.is_alive()
            assert client.get("/api/state").json()["daily_call"] is None
            assert client.post("/api/settings", json=body).status_code == 200
            assert client.get("/api/settings").json()["movement"]["speed_kmh"] == 510
            assert client.post("/api/companies/ТК1/settings", json=company_body).status_code == 200
            assert client.get("/api/companies/ТК1/settings").json()["cost_rub_per_km"] == 90
        finally:
            hold.release.set()
            worker.join(5)


def test_lite_stream_includes_daily_call(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        with client.stream("GET", "/api/stream", params={"lite": 1}) as response:
            assert response.status_code == 200
            chunk = ""
            for piece in response.iter_text():
                chunk += piece
                if "\n\n" in chunk:
                    break
        assert '"daily_call": null' in chunk
        assert "companies" not in chunk


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
def test_settings_editor_pauses_and_shows_model_parameters_without_reload() -> None:
    completed = subprocess.run(
        ["node", str(RUNNER), str(STATIC / "settings-kit.js")],
        check=False,
        text=True,
        capture_output=True,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stdout + completed.stderr)
