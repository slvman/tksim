"""Кадры SSE из потоков threadpool и остановка мира с ошибкой в UI."""

import asyncio
import threading

from fastapi.testclient import TestClient

from tksim.web.app import _loop, create_app
from tksim.world.engine import InvariantError


def _boom(*_args, **_kwargs):
    raise InvariantError("машина на двух грузах")


def test_publish_from_worker_thread_reaches_subscriber(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    session = app.state.session
    subscribed = threading.Event()
    got: dict = {}

    async def listen() -> None:
        queue = session.subscribe()
        subscribed.set()
        got["frame"] = await asyncio.wait_for(queue.get(), timeout=2)

    def serve() -> None:
        # debug-режим ловит вызовы event loop из чужого потока вместо тихой порчи очереди.
        try:
            asyncio.run(listen(), debug=True)
        except BaseException as exc:
            got["error"] = exc

    thread = threading.Thread(target=serve)
    thread.start()
    assert subscribed.wait(2)
    session.publish({"frame": 1})
    session.publish({"frame": 2})
    thread.join(5)
    assert "error" not in got
    assert got["frame"] == {"frame": 2}
    session.close()


def test_tick_error_pauses_world_and_reaches_stream(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    session = app.state.session
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        _boom()

    monkeypatch.setattr(session.sim, "tick", broken)

    async def run() -> list[dict]:
        queue = session.subscribe()
        loop_task = asyncio.create_task(_loop(session))
        await asyncio.sleep(session.tick_seconds * 4)
        loop_task.cancel()
        frames = []
        while not queue.empty():
            frames.append(queue.get_nowait())
        return frames

    frames = asyncio.run(run())
    assert len(calls) == 1
    assert frames and frames[-1]["error"] == "InvariantError: машина на двух грузах"
    assert frames[-1]["clock"]["paused"] is True
    snap = session.snapshot()
    assert snap["error"] == "InvariantError: машина на двух грузах"
    session.close()


def test_step_error_is_reported_and_reset_clears_it(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        assert client.get("/api/state").json()["error"] is None
        monkeypatch.setattr(session.sim, "step", _boom)
        failed = client.post("/api/sim/step")
        assert failed.status_code == 200
        assert failed.json()["error"] == "InvariantError: машина на двух грузах"
        assert client.post("/api/sim/resume").json()["paused"] is True
        sim_now = client.get("/api/state").json()["clock"]["sim_now"]
        session.tick(60)
        assert client.get("/api/state").json()["clock"]["sim_now"] == sim_now
        fresh = client.post("/api/sim/reset").json()
        assert fresh["error"] is None
        assert fresh["clock"]["paused"] is False
