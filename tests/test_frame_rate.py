"""Цикл тиков шлёт кадр SSE не чаще раза в секунду и не строит снимок без подписчиков."""

import asyncio
import time

from tksim.web.app import FRAME_SECONDS, _loop, create_app


def _count_calls(monkeypatch, session, name: str) -> list[float]:
    calls: list[float] = []
    real = getattr(session, name)

    def counted(*args, **kwargs):
        # Тик идёт в рабочем потоке, чтобы кадр дневного вызова ушёл, пока модель отвечает.
        calls.append(time.monotonic())
        return real(*args, **kwargs)

    monkeypatch.setattr(session, name, counted)
    return calls


async def _run_loop(session, seconds: float, *, subscribe: bool) -> None:
    if subscribe:
        session.subscribe()
    task = asyncio.create_task(_loop(session))
    await asyncio.sleep(seconds)
    task.cancel()


def test_frames_at_most_once_per_second(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    session = app.state.session
    ticks = _count_calls(monkeypatch, session, "tick")
    frames = _count_calls(monkeypatch, session, "publish")
    asyncio.run(_run_loop(session, FRAME_SECONDS * 2.3, subscribe=True))
    assert len(ticks) >= 10
    assert 2 <= len(frames) <= 3
    assert all(b - a >= FRAME_SECONDS * 0.95 for a, b in zip(frames, frames[1:]))
    session.close()


def test_no_snapshot_without_subscribers(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    session = app.state.session
    ticks = _count_calls(monkeypatch, session, "tick")
    snapshots = _count_calls(monkeypatch, session, "snapshot")
    start = session.engine.clock.now
    asyncio.run(_run_loop(session, FRAME_SECONDS * 1.2, subscribe=False))
    assert len(ticks) >= 4
    assert snapshots == []
    assert session.engine.clock.now > start
    session.close()
