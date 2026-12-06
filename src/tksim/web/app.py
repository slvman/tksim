"""Локальный дашборд: снимок мира, SSE и пресеты скорости."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import tempfile
import time
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from tksim.web.algorithm import AlgorithmConflict
from tksim.web.session import LiveSession
from tksim.web.settings import ModelBusy, SettingsError

STATIC = Path(__file__).resolve().parent / "static"
# Часы и машины браузер ведёт сам от якоря снимка, поэтому кадра в секунду хватает.
FRAME_SECONDS = 1.0


class SpeedIn(BaseModel):
    accel: int


class EditingIn(BaseModel):
    held: bool
    editor_id: str = Field(default="legacy", min_length=1, max_length=128)
    sequence: int | None = Field(default=None, ge=0)


class ModelIn(BaseModel):
    enabled: bool


def create_app(
    *,
    db_path: Path | None = None,
    seed: int = 4,
    autostart: bool = True,
    settings_path: Path | None = None,
    company_settings_path: Path | None = None,
    algorithm_path: Path | None = None,
    archive_path: Path | None = None,
) -> FastAPI:
    path = db_path or Path(tempfile.gettempdir()) / "tksim-live.sqlite"
    session = LiveSession(
        path,
        seed=seed,
        settings_path=settings_path,
        company_settings_path=company_settings_path,
        algorithm_path=algorithm_path,
        archive_path=archive_path,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_loop(session)) if autostart else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            session.close()

    app = FastAPI(lifespan=lifespan)
    app.state.session = session

    @app.middleware("http")
    async def revalidate_pages(request: Request, call_next: Callable[[Request], Awaitable[Any]]) -> Any:
        response = await call_next(request)
        path = request.url.path
        # HTML и статика без долгого heuristic-cache: иначе после выкладки остаётся старый company.js
        # и панели компании рисуют только заголовки.
        if (
            path == "/"
            or path.startswith("/static/")
            or path.startswith("/company/")
            or path.startswith("/settings")
            or path == "/margin"
            or path == "/model"
            or path == "/runs"
            or path.startswith("/algorithm")
        ):
            response.headers["Cache-Control"] = "no-cache"
        return response

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/settings")
    def settings_page() -> FileResponse:
        return FileResponse(STATIC / "settings.html")

    @app.get("/settings/companies")
    def company_settings_index() -> FileResponse:
        return FileResponse(STATIC / "company-settings.html")

    @app.get("/margin")
    def margin_page() -> FileResponse:
        return FileResponse(STATIC / "margin.html")

    @app.get("/model")
    def model_page() -> FileResponse:
        return FileResponse(STATIC / "model.html")

    @app.get("/runs")
    def runs_page() -> FileResponse:
        return FileResponse(STATIC / "runs.html")

    @app.get("/algorithm")
    def algorithm_index() -> RedirectResponse:
        carriers = session.carrier_ids()
        if not carriers:
            raise HTTPException(status_code=404, detail="carrier not found")
        return RedirectResponse(f"/company/{quote(carriers[0])}/algorithm", status_code=307)

    @app.get("/algorithm/forwarder")
    def forwarder_algorithm_index() -> RedirectResponse:
        forwarders = session.forwarder_ids()
        if not forwarders:
            raise HTTPException(status_code=404, detail="forwarder not found")
        return RedirectResponse(f"/company/{quote(forwarders[0])}/algorithm", status_code=307)

    @app.get("/company/{company_id}/algorithm")
    def algorithm_page(company_id: str) -> FileResponse:
        # Редактор один: схему ТК или экспедитора он рисует по ответу API.
        if not session.has_algorithm(company_id):
            raise HTTPException(status_code=404, detail="company not found")
        return FileResponse(STATIC / "algorithm.html")

    @app.get("/company/{company_id}/settings")
    def company_settings_page(company_id: str) -> FileResponse:
        if session.company_settings(company_id) is None:
            raise HTTPException(status_code=404, detail="company not found")
        return FileResponse(STATIC / "company-settings.html")

    @app.get("/company/{company_id}")
    def company_page(company_id: str) -> FileResponse:
        # Не собирать весь снимок только ради 404: этот же снимок потом просит страница.
        if not session.has_company(company_id):
            raise HTTPException(status_code=404, detail="company not found")
        return FileResponse(STATIC / "company.html", headers={"Cache-Control": "no-cache"})

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        return session.snapshot()

    @app.get("/api/companies")
    def companies() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = session.snapshot()["companies"]
        return rows

    @app.get("/api/companies/{company_id}")
    def company(company_id: str) -> dict[str, Any]:
        payload = session.company(company_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="company not found")
        return payload

    @app.get("/api/margin-model")
    def margin_model() -> dict[str, Any]:
        return session.margin_model()

    @app.get("/api/events")
    def events(company: str | None = None, type: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        chosen = session.system.journal_limit if limit is None else limit
        return session.events(
            company=company or None,
            kind=type or None,
            limit=max(1, min(chosen, session.system.journal_limit_max)),
        )

    @app.get("/api/settings")
    def read_settings() -> dict[str, Any]:
        return session.system_payload()

    @app.get("/api/settings/defaults")
    def read_settings_defaults() -> dict[str, Any]:
        return session.system_defaults()

    @app.post("/api/settings")
    async def write_settings(request: Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=422, detail="Не удалось прочитать JSON") from exc
        try:
            return await asyncio.to_thread(session.update_system, payload)
        except ModelBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/model")
    def model() -> dict[str, Any]:
        return session.model()

    @app.get("/api/model/settings")
    def read_model_settings() -> dict[str, Any]:
        return session.model_settings()

    @app.get("/api/model/settings/defaults")
    def read_model_defaults() -> dict[str, Any]:
        return session.model_defaults()

    @app.post("/api/model/settings")
    async def write_model_settings(request: Request) -> dict[str, Any]:
        payload = await _json(request)
        try:
            return await asyncio.to_thread(session.update_model, payload)
        except ModelBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/companies/{company_id}/settings")
    def read_company_settings(company_id: str) -> dict[str, Any]:
        payload = session.company_settings(company_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="company not found")
        return payload

    @app.get("/api/companies/{company_id}/settings/defaults")
    def read_company_defaults(company_id: str) -> dict[str, Any]:
        payload = session.company_defaults(company_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="company not found")
        return payload

    @app.post("/api/companies/{company_id}/settings")
    async def write_company_settings(company_id: str, request: Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=422, detail="Не удалось прочитать JSON") from exc
        try:
            return await asyncio.to_thread(session.update_company, company_id, payload)
        except ModelBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="company not found") from exc
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/companies/{company_id}/settings/copy")
    async def copy_company_settings(company_id: str, request: Request) -> dict[str, Any]:
        payload = await _json(request)
        source = payload.get("source") if isinstance(payload, dict) else None
        try:
            return await asyncio.to_thread(session.copy_company_settings, company_id, source)
        except ModelBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="company not found") from exc
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    async def _json(request: Request) -> Any:
        try:
            return await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=422, detail="Не удалось прочитать JSON") from exc

    def _carrier(company_id: str) -> None:
        """Компания со схемой решений: ТК или экспедитор."""
        if not session.has_algorithm(company_id):
            raise HTTPException(status_code=404, detail="company not found")

    @app.get("/api/companies/{company_id}/algorithm")
    def read_algorithm(company_id: str) -> dict[str, Any]:
        _carrier(company_id)
        try:
            return session.algorithm(company_id)
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/companies/{company_id}/algorithm")
    async def write_algorithm(company_id: str, request: Request, base: str | None = None) -> dict[str, Any]:
        _carrier(company_id)
        payload = await _json(request)
        try:
            return await asyncio.to_thread(session.update_algorithm, company_id, payload, base)
        except AlgorithmConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.delete("/api/companies/{company_id}/algorithm")
    async def follow_default_algorithm(company_id: str) -> dict[str, Any]:
        _carrier(company_id)
        try:
            return await asyncio.to_thread(session.follow_default_algorithm, company_id)
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/algorithm/default")
    async def write_default_algorithm(request: Request, company: str | None = None) -> dict[str, Any]:
        if company is not None:
            _carrier(company)
        payload = await _json(request)
        try:
            return await asyncio.to_thread(session.save_default_algorithm, payload, company)
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/dialogs")
    def dialogs(
        company: str | None = None,
        cargo: str | None = None,
        with_deal: bool = False,
    ) -> list[dict[str, Any]]:
        return session.dialogs(
            company=company or None,
            cargo=cargo or None,
            with_deal=with_deal,
        )

    @app.get("/api/dialogs/{conversation_id}")
    def dialog(conversation_id: str) -> dict[str, Any]:
        payload = session.dialog(conversation_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="dialog not found")
        return payload

    @app.get("/api/cargos/{cargo_id}")
    def cargo(cargo_id: str) -> dict[str, Any]:
        payload = session.cargo(cargo_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="cargo not found")
        return payload

    @app.get("/api/stream")
    async def stream(request: Request, lite: int = 0) -> StreamingResponse:
        queue = session.subscribe()

        def pack(payload: dict[str, Any]) -> str:
            # Страница компании только ждёт «мир изменился» и сама берёт /api/companies.
            # Полный снимок в SSE она всё равно разбирает в главном потоке и не успевает нарисовать строки.
            if not lite:
                return _frame(payload)
            clock = payload.get("clock") if isinstance(payload, dict) else None
            return _frame(
                {
                    "lite": True,
                    "sim_now": clock.get("sim_now") if isinstance(clock, dict) else None,
                    "error": payload.get("error") if isinstance(payload, dict) else None,
                    # Страницы настроек по этому полю закрывают редактор, пока модель пишет параметры.
                    "daily_call": payload.get("daily_call") if isinstance(payload, dict) else None,
                }
            )

        async def frames() -> AsyncIterator[str]:
            try:
                yield pack(session.snapshot())
                while not await request.is_disconnected():
                    try:
                        payload = await asyncio.wait_for(queue.get(), timeout=15)
                    except TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    yield pack(payload)
            finally:
                session.unsubscribe(queue)

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/sim/speed")
    def speed(body: SpeedIn) -> dict[str, Any]:
        try:
            session.set_speed(body.accel)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        clock: dict[str, Any] = session.snapshot()["clock"]
        return clock

    @app.post("/api/sim/pause")
    def pause() -> dict[str, Any]:
        session.pause()
        clock: dict[str, Any] = session.snapshot()["clock"]
        return clock

    @app.post("/api/sim/editing")
    def editing(body: EditingIn) -> dict[str, Any]:
        session.set_editing(body.held, editor_id=body.editor_id, sequence=body.sequence)
        clock: dict[str, Any] = session.snapshot()["clock"]
        return clock

    @app.post("/api/sim/model")
    async def model_switch(body: ModelIn) -> dict[str, Any]:
        # Не на цикле событий: если модель как раз отвечает, переключение ждёт конца вызова.
        await asyncio.to_thread(session.set_model, body.enabled)
        payload = session.snapshot()
        session.publish(payload)
        return {"model_enabled": payload["model_enabled"]}

    @app.post("/api/sim/resume")
    def resume() -> dict[str, Any]:
        session.resume()
        clock: dict[str, Any] = session.snapshot()["clock"]
        return clock

    @app.post("/api/sim/step")
    def step() -> dict[str, Any]:
        try:
            session.step()
            payload = session.snapshot()
        except Exception as exc:
            traceback.print_exc()
            payload = session.fail(exc)
        session.publish(payload)
        return payload

    @app.get("/api/runs")
    def saved_runs() -> list[dict[str, Any]]:
        return session.saved_runs()

    @app.get("/api/runs/compare")
    def compare_runs(id: Annotated[list[str], Query()]) -> dict[str, Any]:
        chosen = [item for item in id if item]
        if len(chosen) < 2:
            raise HTTPException(status_code=422, detail="Нужны хотя бы два прогона")
        try:
            return session.compare_saved(chosen)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Прогон не найден") from exc

    @app.get("/api/runs/{run_id}")
    def saved_run(run_id: str) -> dict[str, Any]:
        payload = session.saved_run(run_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="Прогон не найден")
        return payload

    @app.post("/api/sim/reset")
    def reset() -> dict[str, Any]:
        session.reset()
        payload = session.snapshot()
        session.publish(payload)
        return payload

    return app


async def _loop(session: LiveSession) -> None:
    tick = session.tick_seconds
    published = -math.inf
    while True:
        await asyncio.sleep(tick)
        if session.error:
            continue
        try:
            # Тик не на цикле событий: пока модель отвечает, SSE успевает отдать кадр «считает».
            await asyncio.to_thread(session.tick, tick)
            announced = session.take_daily_announced()
            if not session.subscribers or (not announced and time.monotonic() - published < FRAME_SECONDS):
                continue
            payload = session.snapshot()
        except Exception as exc:
            traceback.print_exc()
            payload = session.fail(exc)
        session.publish(payload)
        published = time.monotonic()


def _frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
