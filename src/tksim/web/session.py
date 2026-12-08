"""Один локальный прогон: LocalBus, снимок ставок или демо, журнал для экрана."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Any

from tksim.agents.daily import DAILY_COMPANY, DailyParameterAgent, OpenAIParameterClient, parameter_chart
from tksim.algorithm import Algorithm
from tksim.labels import label, truck_title
from tksim.money import rubles
from tksim.rates.snapshot import open_default_provider, rates_status
from tksim.scenario import Scenario, load_scenario
from tksim.sim.runner import Deal, WorldSim, _money, _when
from tksim.web import forwarder_algorithm as forwarder_schemes
from tksim.web.algorithm import (
    AlgorithmConflict,
    AlgorithmStore,
    algorithm_payload,
    apply_algorithm,
    load_algorithm_overlay,
    load_store,
    parse_document,
    revision,
    write_store,
)
from tksim.web.algorithm import (
    algorithm_path as default_algorithm_path,
)
from tksim.web.archive import (
    RunArchive,
    finance_document,
    long_enough,
    refuse_same_file,
    saved_runs_path,
    settings_document,
)
from tksim.web.company import build_company
from tksim.web.company_settings import (
    CompanyPatch,
    apply_company_patch,
    copy_settings_patch,
    load_company_overlay,
    overlay_notes,
    parse_company_patch,
    patch_from_company,
    write_company_patch,
)
from tksim.web.company_settings import (
    company_settings_path as default_company_settings_path,
)
from tksim.web.feed import cargo_card, dialog_detail, dialogs_seq, list_dialogs
from tksim.web.margin import build_margin_model
from tksim.web.pulse import DialogPulse
from tksim.web.settings import (
    ModelBusy,
    SettingsError,
    SystemSettings,
    apply_system_settings,
    load_system_settings,
    system_settings_path,
    write_system_settings,
)
from tksim.web.snapshot import build_snapshot
from tksim.world.engine import TruckRuntime, WorldEngine


def model_switch_path(settings_path: Path) -> Path:
    """Рядом с ``system_settings.json``. В git не входит."""
    return Path(settings_path).with_name("model_switch.json")


def load_model_enabled(path: Path) -> bool:
    """Нет файла, нет поля ``enabled`` или это не boolean — выключено. Файл не переписывается."""
    if not path.is_file():
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    if not isinstance(raw, dict) or "enabled" not in raw:
        return False
    enabled = raw["enabled"]
    if not isinstance(enabled, bool):
        return False
    return enabled


def write_model_enabled(path: Path, enabled: bool) -> None:
    """Записать выбор пользователя. Остальные ключи файла остаются."""
    payload: dict[str, Any] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            raw = None
        if isinstance(raw, dict):
            payload = {key: raw[key] for key in raw}
    payload["enabled"] = enabled
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


class _Hold:
    """Замок снимка, который дневной вызов отпускает на время сети. Мир при этом остаётся занят."""

    def __init__(self, session: LiveSession) -> None:
        self._session = session
        self.held = False

    def acquire_lock(self) -> None:
        if not self.held:
            self._session._lock.acquire()
            self.held = True

    def release_lock(self) -> None:
        if self.held:
            self._session._lock.release()
            self.held = False


class LiveSession:
    def __init__(
        self,
        db_path: Path,
        *,
        seed: int,
        pulse: DialogPulse | None = None,
        settings_path: Path | None = None,
        company_settings_path: Path | None = None,
        algorithm_path: Path | None = None,
        archive_path: Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.archive_path = Path(archive_path) if archive_path is not None else saved_runs_path()
        refuse_same_file(self.archive_path, self.db_path)
        self.seed = seed
        self.settings_path = Path(settings_path) if settings_path is not None else system_settings_path()
        self.company_settings_path = (
            Path(company_settings_path) if company_settings_path is not None else default_company_settings_path()
        )
        self.algorithm_path = Path(algorithm_path) if algorithm_path is not None else default_algorithm_path()
        # Схемы экспедиторов лежат рядом со схемами ТК.
        self.forwarder_algorithm_path = forwarder_schemes.forwarder_algorithm_path(self.algorithm_path)
        self._lock = threading.Lock()
        self._world = threading.Lock()
        self._hold_box: _Hold | None = None
        self._daily_announced = False
        # Выключатель живёт дольше прогона: «Сброс» его не возвращает.
        # Нет файла — выключено. Сохранённое true читается как есть и при старте не затирается.
        self.model_switch_path = model_switch_path(self.settings_path)
        self.model_enabled = load_model_enabled(self.model_switch_path)
        self.subscribers: dict[asyncio.Queue[dict[str, Any]], asyncio.AbstractEventLoop] = {}
        self.pulse = pulse or DialogPulse()
        self.system = SystemSettings.from_scenario(load_scenario())
        self._boot()

    def _boot(self) -> None:
        scenario = load_scenario()
        # Чистый toml без оверлеев: с ним страницы настроек сравнивают текущие значения.
        self._toml = scenario
        self.system = load_system_settings(scenario, self.settings_path)
        scenario = apply_system_settings(scenario, self.system)
        scenario = load_company_overlay(scenario, self.company_settings_path)
        scenario = load_algorithm_overlay(scenario, self.algorithm_path)
        scenario = forwarder_schemes.load_overlay(scenario, self.forwarder_algorithm_path)
        self.pulse.window = timedelta(seconds=self.system.sim_hour_seconds)
        self.pulse.day_start = scenario.day_start
        self.pulse.day_end = scenario.day_end
        self.engine = WorldEngine(scenario, seed=self.seed, db_path=self.db_path, bus_mode="local")
        provider = open_default_provider()
        rates = rates_status(provider)
        captured = rates.get("captured_on")
        self.engine.store.note_rates(
            self.engine.run_id,
            kind=str(rates.get("kind") or ""),
            label=str(rates.get("label") or ""),
            captured_on=captured if isinstance(captured, str) else None,
        )
        self.sim = WorldSim(
            self.engine,
            provider,
            seed=self.seed,
            daily_agent=DailyParameterAgent(
                OpenAIParameterClient(config=lambda: self.system.daily_call()),
                timeout_s=lambda: self.system.daily_call().wait_s(),
                history_days=lambda: self.system.daily_agent_history_days,
                every_n_days=lambda: self.system.daily_agent_every_n_days,
            ),
        )
        self.sim.during_daily_call = self._during_daily_call
        self.sim.daily_enabled = self.model_enabled
        self.sim.scheme_applied = self._store_agent_scheme
        self.tick_seconds = scenario.tick_seconds
        self.journal: list[dict[str, Any]] = []
        self._seq = 0
        self._cargo_rows: dict[str, list[dict[str, Any]]] = {}
        self._indexed_seq = 0
        self._cargo_state: dict[str, str] = {}
        self._offer_state: dict[str, str] = {}
        self._thread_rows: dict[tuple[str, ...], int] = {}
        self._dialog_offers: dict[str, tuple[datetime, dict[str, Any]]] = {}
        self._offers_read = 0
        self._deals: set[str] = set()
        self._ledger_seen: set[str] = set()
        self._delivered_rows: dict[str, dict[str, Any]] = {}
        self._truck_state: dict[str, str] = {}
        self._bus_seen: set[str] = set()
        self._parameter_seen: set[int] = set()
        self.error: str | None = None
        self._closed = False
        self._saved_instance: str | None = None
        # Пауза кнопкой или «Шагом» — отдельно от паузы на время несохранённой правки настроек.
        self._user_paused = False
        self._edit_hold = False
        self._edit_holds: set[str] = set()
        self._edit_sequences: dict[str, int] = {}
        # Файл схем прежней версии при чтении сменил стратегию ТК: это видно в журнале прогона,
        # пока схему не сохранили уже в нынешней версии.
        for note in load_store(self.algorithm_path).notes:
            self._append("clock", [], note, {"scheme_upgrade": True})
        for note in forwarder_schemes.load_store(self.forwarder_algorithm_path).notes:
            self._append("clock", [], note, {"scheme_upgrade": True})
        # Сохранённые настройки компании, которые расходятся со встроенным поведением, — туда же.
        for note in overlay_notes(self.company_settings_path):
            self._append("clock", [], note, {"scheme_upgrade": True})
        self.pulse.reset()
        self._remember()

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Правка мира. Ждёт, если прямо сейчас идёт сетевой вызов дневного агента."""
        self._world.acquire()
        try:
            with self._lock:
                yield
        finally:
            self._world.release()

    @contextmanager
    def _hold(self) -> Iterator[_Hold]:
        """Тик и шаг: мир занят, замок снимка можно отпустить на время ответа модели."""
        self._world.acquire()
        hold = _Hold(self)
        hold.acquire_lock()
        self._hold_box = hold
        try:
            yield hold
        finally:
            self._hold_box = None
            hold.release_lock()
            self._world.release()

    def _during_daily_call(self, run: Callable[[], str]) -> str:
        """Отпустить снимок, отдать кадр «модель считает», дождаться сети, снова занять замок."""
        hold = self._hold_box
        if hold is None:
            return run()
        hold.release_lock()
        try:
            self._daily_announced = True
            self.publish(self.snapshot())
            return run()
        finally:
            hold.acquire_lock()

    def take_daily_announced(self) -> bool:
        """Тик уже показал кадр ожидания: следующий кадр после ответа не откладывать."""
        with self._lock:
            announced = self._daily_announced
            self._daily_announced = False
            return announced

    def close(self) -> None:
        with self._exclusive():
            if self._closed:
                return
            try:
                self._archive_if_long()
            finally:
                self.engine.close()
                self._closed = True

    def tick(self, real_seconds: float) -> None:
        with self._hold():
            if self.error:
                return
            self.sim.tick(real_seconds, on_event=self._capture)
            self._capture()
            self._index_cargo_rows()

    def step(self) -> bool:
        with self._hold():
            if self.error:
                return False
            was_paused = self.engine.clock.paused
            self.engine.pause()
            # «Шаг» оставляет прогон стоять: это пауза пользователя, сохранение настроек её не снимет.
            self._user_paused = True
            moved = self.sim.step()
            self._capture()
            self._index_cargo_rows()
            if not was_paused:
                self._append("clock", [], "Пауза", {"paused": True})
            return moved

    def reset(self) -> None:
        with self._exclusive():
            self._archive_if_long()
            editing = self._edit_holds.copy()
            sequences = self._edit_sequences.copy()
            self.engine.close()
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)
            self._boot()
            self._edit_holds = editing
            self._edit_sequences = sequences
            if editing:
                self._edit_hold = True
                self.engine.pause()
                self._append("clock", [], "Пауза", {"paused": True})
            self._append("clock", [], "Сброс прогона", {"seed": self.seed})

    def _archive_if_long(self) -> None:
        """Журнал и настройки — в архив, если по часам симуляции прошло не меньше 14 суток."""
        if self._closed:
            return
        clock = self.engine.clock
        if not long_enough(clock.start, clock.now):
            return
        if self.engine.instance_id == self._saved_instance:
            return
        rates = rates_status(self.sim.provider)
        RunArchive(self.archive_path).put(
            run_id=self.engine.instance_id,
            seed=self.seed,
            sim_start=clock.start,
            sim_end=clock.now,
            rates=rates,
            model_enabled=self.model_enabled,
            log_source="journal",
            settings=settings_document(
                self.engine.scenario,
                self.system,
                seed=self.seed,
                model_enabled=self.model_enabled,
                rates=rates,
            ),
            finance=finance_document(self.sim),
            journal=list(self.journal),
            live_path=self.db_path,
        )
        self._saved_instance = self.engine.instance_id

    def saved_runs(self) -> list[dict[str, Any]]:
        return RunArchive(self.archive_path).list_summaries()

    def saved_run(self, run_id: str) -> dict[str, Any] | None:
        return RunArchive(self.archive_path).get(run_id)

    def compare_saved(self, run_ids: list[str]) -> dict[str, Any]:
        return RunArchive(self.archive_path).compare(run_ids)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._note_dialogs()
            payload = build_snapshot(self.sim, pulse=self.pulse)
            payload["journal_seq"] = self._seq
            payload["journal_query_limit"] = self.system.journal_query_limit
            payload["dialogs_seq"] = dialogs_seq(self.sim)
            payload["error"] = self.error
            payload["model_enabled"] = self.model_enabled
            return payload

    def fail(self, exc: Exception) -> dict[str, Any]:
        """Мир после исключения может быть несогласован: стоит на паузе до сброса, кадр несёт текст ошибки."""
        with self._exclusive():
            self.error = f"{type(exc).__name__}: {exc}"
            self.engine.clock.pause()
        try:
            return self.snapshot()
        except Exception:
            return {"error": self.error}

    def dialogs(self, *, company: str | None, cargo: str | None, with_deal: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            return list_dialogs(self.sim, company=company, cargo=cargo, with_deal=with_deal)

    def dialog(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            return dialog_detail(self.sim, conversation_id)

    def cargo(self, cargo_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._index_cargo_rows()
            return cargo_card(self.sim, cargo_id, list(self._cargo_rows.get(cargo_id, [])))

    def _index_cargo_rows(self) -> None:
        """Записи по грузу для карточки.

        Общий журнал режется до journal_cap и схлопывает переписку, а этот индекс копится отдельно и не режется.
        """
        fresh = []
        for item in reversed(self.journal):
            if item["id"] <= self._indexed_seq:
                break
            fresh.append(item)
        for item in reversed(fresh):
            cargo_id = item["detail"].get("cargo_id")
            if cargo_id:
                self._cargo_rows.setdefault(cargo_id, []).append(item)
        self._indexed_seq = self._seq

    def has_company(self, company_id: str) -> bool:
        with self._lock:
            return any(item.company_id == company_id for item in self.engine.scenario.companies)

    def company(self, company_id: str) -> dict[str, Any] | None:
        with self._lock:
            return build_company(self.sim, company_id)

    def margin_model(self) -> dict[str, Any]:
        with self._lock:
            return build_margin_model(self.sim)

    def events(self, *, company: str | None, kind: str | None, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.journal
            if company:
                rows = [item for item in rows if not item["companies"] or company in item["companies"]]
            if kind:
                rows = [item for item in rows if item["type"] == kind]
            return list(reversed(rows[-limit:]))

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        """Вызывать из корутины: очередь привязана к её event loop."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        with self._lock:
            self.subscribers[queue] = asyncio.get_running_loop()
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self.subscribers.pop(queue, None)

    def publish(self, payload: dict[str, Any]) -> None:
        """Из любого потока: синхронные эндпоинты FastAPI работают в threadpool, а asyncio.Queue не потокобезопасна."""
        with self._lock:
            targets = list(self.subscribers.items())
        for queue, loop in targets:
            try:
                loop.call_soon_threadsafe(_offer, queue, payload)
            except RuntimeError:
                continue

    def set_speed(self, accel: int) -> None:
        with self._exclusive():
            self.engine.set_accel(accel)

    def pause(self) -> None:
        with self._exclusive():
            self._user_paused = True
            self.engine.pause()
            self._append("clock", [], "Пауза", {"paused": True})

    def resume(self) -> None:
        with self._exclusive():
            if self.error:
                return
            self._user_paused = False
            # Несохранённая правка держит паузу: «Пуск» запоминает желание ехать, но часы не трогает.
            if self._edit_hold:
                return
            self.engine.resume()
            self._append("clock", [], "Пуск", {"paused": False})

    def set_model(self, enabled: bool) -> None:
        """Включить или выключить вызов дневного агента. Идущий вызов дождётся конца: замок мира занят им."""
        with self._exclusive():
            if enabled == self.model_enabled:
                return
            self.model_enabled = enabled
            self.sim.daily_enabled = enabled
            write_model_enabled(self.model_switch_path, enabled)
            self._append(
                "clock",
                [],
                "Модель включена" if enabled else "Модель выключена: прогон без вызова модели",
                {"model_enabled": enabled},
            )

    def set_editing(self, held: bool, *, editor_id: str = "legacy", sequence: int | None = None) -> None:
        """Пауза на время несохранённой правки настроек. Снятие возвращает состояние до неё.

        Уже стоявший прогон (кнопка «Пауза», «Шаг», ошибка) сохранение не запускает.
        Повтор того же флага ничего не пишет в журнал.
        """
        with self._exclusive():
            if sequence is not None:
                if sequence <= self._edit_sequences.get(editor_id, -1):
                    return
                self._edit_sequences[editor_id] = sequence
            if held:
                self._edit_holds.add(editor_id)
            else:
                self._edit_holds.discard(editor_id)
            editing = bool(self._edit_holds)
            if editing == self._edit_hold:
                return
            self._edit_hold = editing
            if editing:
                if not self.engine.clock.paused:
                    self.engine.pause()
                    self._append("clock", [], "Пауза", {"paused": True})
                return
            if self._user_paused or self.error is not None or not self.engine.clock.paused:
                return
            self.engine.resume()
            self._append("clock", [], "Пуск", {"paused": False})

    def _reject_if_model(self) -> None:
        """Пока модель отвечает, снимок уже отпущен: отказ не ждёт конца вызова."""
        with self._lock:
            if self.sim.daily_call is not None:
                raise ModelBusy("Модель переписывает параметры: сохранение откроется, когда она закончит.")

    def system_payload(self) -> dict[str, Any]:
        with self._lock:
            return self.system.to_dict()

    def update_system(self, payload: Any) -> dict[str, Any]:
        """Проверить, применить к живому миру и записать оверлей. При ошибке файл не трогаем.

        Настройки модели живут на своей странице: без ``agent`` в теле берём текущие.
        """
        self._reject_if_model()
        with self._exclusive():
            if isinstance(payload, dict) and "agent" not in payload:
                payload = {**payload, "agent": self.system.to_dict()["agent"]}
            return self._apply_system(payload)

    def model_settings(self) -> dict[str, Any]:
        with self._lock:
            return {"agent": self.system.to_dict()["agent"]}

    def model_defaults(self) -> dict[str, Any]:
        with self._lock:
            return {"agent": SystemSettings.from_scenario(self._toml).to_dict()["agent"]}

    def update_model(self, payload: Any) -> dict[str, Any]:
        """Только раздел ``agent``: остальные общие настройки остаются как есть."""
        if not isinstance(payload, dict) or "agent" not in payload:
            raise SettingsError("Ожидается объект JSON с разделом agent")
        self._reject_if_model()
        with self._exclusive():
            data = {**self.system.to_dict(), "agent": payload["agent"]}
            return {"agent": self._apply_system(data)["agent"]}

    def model(self) -> dict[str, Any]:
        """Страница модели: кто её компания, идёт ли вызов и журнал её решений по дням."""
        with self._lock:
            company_id = self._daily_company() or DAILY_COMPANY
            company = next(
                (item for item in self.engine.scenario.companies if item.company_id == company_id),
                None,
            )
            rows = [row for row in self.sim.parameter_journal if row.company_id == company_id]
            return {
                "company_id": company_id,
                "company_name": company.name if company is not None else company_id,
                "enabled": self.sim.daily_agent is not None and self.sim.daily_enabled,
                "daily_call": None if self.sim.daily_call is None else dict(self.sim.daily_call),
                "parameter_journal": [row.public() for row in rows],
                "parameter_chart": parameter_chart(rows),
            }

    def _apply_system(self, payload: Any) -> dict[str, Any]:
        settings = SystemSettings.parse(
            payload,
            company_count=len(self.engine.scenario.companies),
            presets=self.engine.scenario.speed.presets,
        )
        old_default = self.engine.scenario.speed.default_local
        scenario = apply_system_settings(self.engine.scenario, settings)
        self.engine.scenario = scenario
        self.sim.generator.scenario = scenario
        self.sim.generator.sync_rates(self.engine.clock.now)
        self.sim.bus.dialog_limit = scenario.policy.open_dialogs_max
        self.pulse.window = timedelta(seconds=settings.sim_hour_seconds)
        self.pulse.day_start = scenario.day_start
        self.pulse.day_end = scenario.day_end
        before = self.engine.clock.now
        self.engine.clock.set_day(scenario.day_start, scenario.day_end)
        if self.engine.clock.now != before:
            self.sim._interrupt_dialogs(before)
        self.system = settings
        if len(self.journal) > settings.journal_cap:
            self.journal = self.journal[-settings.journal_cap :]
        if self.engine.clock.accel == old_default:
            self.engine.set_accel(settings.default_local)
        write_system_settings(self.settings_path, settings)
        return settings.to_dict()

    def system_defaults(self) -> dict[str, Any]:
        """Настройки системы из одного ``scenario.toml``, без ``system_settings.json``."""
        with self._lock:
            return SystemSettings.from_scenario(self._toml).to_dict()

    def company_settings(self, company_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._company_settings_payload(company_id)

    def company_defaults(self, company_id: str) -> dict[str, Any] | None:
        """Параметры компании из одного ``scenario.toml``, без ``company_settings.json``."""
        with self._lock:
            try:
                return patch_from_company(self._toml, company_id).to_dict()
            except KeyError:
                return None

    def update_company(self, company_id: str, payload: Any) -> dict[str, Any]:
        """Проверить, применить к живому миру и дописать оверлей этой компании."""
        self._reject_if_model()
        with self._exclusive():
            try:
                company = self.engine.scenario.find_company(company_id)
            except KeyError as exc:
                raise KeyError(company_id) from exc
            cities = {city.sim_code for city in self.engine.scenario.cities}
            patch = parse_company_patch(payload, kind=company.kind, cities=cities)
            return self._commit_company_patch(company_id, patch)

    def copy_company_settings(self, company_id: str, source_id: Any) -> dict[str, Any]:
        """Записать в текущую компанию настройки другой той же роли. Имя и история не переносятся.

        У ТК число машин остаётся своим: парк и его история не переезжают.
        """
        self._reject_if_model()
        with self._exclusive():
            try:
                target = self.engine.scenario.find_company(company_id)
            except KeyError as exc:
                raise KeyError(company_id) from exc
            if target.kind == "carrier":
                pick = "Выберите ТК, с которой скопировать настройки"
                another = "Выберите другую ТК"
                same_role = "Скопировать настройки можно только между ТК"
            elif target.kind == "forwarder":
                pick = "Выберите экспедитора, с которого скопировать настройки"
                another = "Выберите другого экспедитора"
                same_role = "Скопировать настройки можно только между экспедиторами"
            else:
                raise SettingsError("Скопировать настройки можно только между ТК или экспедиторами")
            if not isinstance(source_id, str) or not source_id.strip():
                raise SettingsError(pick)
            source_id = source_id.strip()
            if source_id == company_id:
                raise SettingsError(another)
            try:
                source = self.engine.scenario.find_company(source_id)
            except KeyError as exc:
                raise SettingsError("Нет такой компании") from exc
            if source.kind != target.kind:
                raise SettingsError(same_role)
            patch = copy_settings_patch(
                patch_from_company(self.engine.scenario, source_id),
                patch_from_company(self.engine.scenario, company_id),
            )
            return self._commit_company_patch(company_id, patch)

    def _commit_company_patch(self, company_id: str, patch: CompanyPatch) -> dict[str, Any]:
        scenario = apply_company_patch(self.engine.scenario, company_id, patch)
        self.engine.scenario = scenario
        self.sim.generator.scenario = scenario
        pending = self.engine.sync_roster()
        write_company_patch(self.company_settings_path, company_id, patch)
        self._store_company_tuning(company_id)
        body = self._company_settings_payload(company_id)
        assert body is not None
        body["fleet_pending"] = [truck_id for truck_id in pending if truck_id.startswith(f"{company_id}-")]
        return body

    def _store_company_tuning(self, company_id: str) -> None:
        """Параметры ТК в файле схемы — те же, что в прогоне. Узлы схемы не подменяются.

        Файл не трогаем, если эти числа и так совпали: чужой вариант и вариант по умолчанию остаются.
        """
        company = self.engine.scenario.find_company(company_id)
        if company.kind != "carrier":
            return
        store = load_store(self.algorithm_path)
        if store.effective(company_id).params == company.flow.params:
            return
        store.companies[company_id] = company.flow
        write_store(self.algorithm_path, store)

    def is_carrier(self, company_id: str) -> bool:
        with self._lock:
            return any(
                item.company_id == company_id and item.kind == "carrier" for item in self.engine.scenario.companies
            )

    def carrier_ids(self) -> list[str]:
        with self._lock:
            return [item.company_id for item in self.engine.scenario.companies if item.kind == "carrier"]

    def forwarder_ids(self) -> list[str]:
        with self._lock:
            return self._forwarder_ids()

    def _forwarder_ids(self) -> list[str]:
        return [item.company_id for item in self.engine.scenario.companies if item.kind == "forwarder"]

    def has_algorithm(self, company_id: str) -> bool:
        """У компании есть схема решений: у ТК — ответ экспедитору, у экспедитора — переговоры с ТК."""
        with self._lock:
            return any(
                item.company_id == company_id and item.kind in {"carrier", "forwarder"}
                for item in self.engine.scenario.companies
            )

    def _is_forwarder(self, company_id: str | None) -> bool:
        return company_id is not None and company_id in self._forwarder_ids()

    def _forwarder_payload(self, store: forwarder_schemes.ForwarderStore, company_id: str) -> dict[str, Any]:
        return forwarder_schemes.algorithm_payload(self.engine.scenario, store, company_id)

    def _update_forwarder_algorithm(self, company_id: str, payload: Any, base: str | None) -> dict[str, Any]:
        algorithm = forwarder_schemes.parse_document(payload)
        store = forwarder_schemes.load_store(self.forwarder_algorithm_path)
        if base is not None and base != revision(store.effective(company_id)):
            raise AlgorithmConflict("Схему успели изменить: её сохранили в другой вкладке.")
        self._use_scenario(forwarder_schemes.apply_algorithm(self.engine.scenario, company_id, algorithm))
        store.companies[company_id] = algorithm
        forwarder_schemes.write_store(self.forwarder_algorithm_path, store)
        return self._forwarder_payload(store, company_id)

    def _follow_default_forwarder(self, company_id: str) -> dict[str, Any]:
        store = forwarder_schemes.load_store(self.forwarder_algorithm_path)
        self._use_scenario(forwarder_schemes.apply_algorithm(self.engine.scenario, company_id, store.shared()))
        store.companies.pop(company_id, None)
        forwarder_schemes.write_store(self.forwarder_algorithm_path, store)
        return self._forwarder_payload(store, company_id)

    def _save_default_forwarder(self, payload: Any, company_id: str) -> dict[str, Any]:
        algorithm = forwarder_schemes.parse_document(payload)
        store = forwarder_schemes.load_store(self.forwarder_algorithm_path)
        store.default = algorithm
        store.companies.pop(company_id, None)
        scenario = self.engine.scenario
        forwarders = self._forwarder_ids()
        for forwarder_id in forwarders:
            if forwarder_id not in store.companies:
                scenario = forwarder_schemes.apply_algorithm(scenario, forwarder_id, store.shared())
        self._use_scenario(scenario)
        forwarder_schemes.write_store(self.forwarder_algorithm_path, store)
        body = self._forwarder_payload(store, company_id)
        body["applied_to"] = [item for item in forwarders if item not in store.companies]
        body["kept_own"] = [item for item in forwarders if item in store.companies]
        return body

    def _daily_company(self) -> str | None:
        agent = self.sim.daily_agent
        return None if agent is None else agent.company_id

    def _algorithm_payload(self, store: AlgorithmStore, company_id: str) -> dict[str, Any]:
        return algorithm_payload(self.engine.scenario, store, company_id, daily_agent=self._daily_company())

    def _store_agent_scheme(self, company_id: str, algorithm: Algorithm) -> None:
        """Дневной агент применил новые числа: они становятся своим вариантом этой ТК в файле.

        Так схема на странице и числа в прогоне — одно и то же, и после сброса прогона
        ТК стартует с чисел агента.
        """
        store = load_store(self.algorithm_path)
        if store.effective(company_id) == algorithm:
            return
        store.companies[company_id] = algorithm
        write_store(self.algorithm_path, store)

    def algorithm(self, company_id: str) -> dict[str, Any]:
        """Схема компании, вариант по умолчанию и палитра блоков: у ТК — ответ экспедитору, у экспедитора — переговоры с ТК."""
        with self._lock:
            if self._is_forwarder(company_id):
                store = forwarder_schemes.load_store(self.forwarder_algorithm_path)
                return self._forwarder_payload(store, company_id)
            return self._algorithm_payload(load_store(self.algorithm_path), company_id)

    def update_algorithm(self, company_id: str, payload: Any, base: str | None = None) -> dict[str, Any]:
        """Сохранить свой вариант ТК и применить его к живому прогону.

        ``base`` — отметка версии, с которой редактор начал правку. Если схема с тех пор
        изменилась (дневной агент, другая вкладка), запись отклоняется: иначе чужие числа
        молча пропали бы. Без ``base`` запись идёт поверх.
        """
        with self._exclusive():
            if self._is_forwarder(company_id):
                return self._update_forwarder_algorithm(company_id, payload, base)
            algorithm = parse_document(payload)
            store = load_store(self.algorithm_path)
            if base is not None and base != revision(store.effective(company_id)):
                raise AlgorithmConflict(
                    "Схему успели изменить: её числа поправил дневной агент или её сохранили в другой вкладке."
                )
            self._use_scenario(apply_algorithm(self.engine.scenario, company_id, algorithm))
            store.companies[company_id] = algorithm
            write_store(self.algorithm_path, store)
            return self._algorithm_payload(store, company_id)

    def follow_default_algorithm(self, company_id: str) -> dict[str, Any]:
        """Снять свой вариант ТК: дальше она идёт по варианту по умолчанию."""
        with self._exclusive():
            if self._is_forwarder(company_id):
                return self._follow_default_forwarder(company_id)
            store = load_store(self.algorithm_path)
            self._use_scenario(apply_algorithm(self.engine.scenario, company_id, store.shared()))
            store.companies.pop(company_id, None)
            write_store(self.algorithm_path, store)
            return self._algorithm_payload(store, company_id)

    def save_default_algorithm(self, payload: Any, company_id: str | None = None) -> dict[str, Any]:
        """Записать вариант по умолчанию. Его получают все ТК без своего варианта и ТК ``company_id``.

        ``company_id`` экспедитора — вариант по умолчанию схемы экспедиторов: у них он свой.
        """
        with self._exclusive():
            if company_id is not None and self._is_forwarder(company_id):
                return self._save_default_forwarder(payload, company_id)
            algorithm = parse_document(payload)
            store = load_store(self.algorithm_path)
            store.default = algorithm
            if company_id is not None:
                store.companies.pop(company_id, None)
            self._apply_default(store)
            write_store(self.algorithm_path, store)
            carriers = [item.company_id for item in self.engine.scenario.companies if item.kind == "carrier"]
            body = self._algorithm_payload(store, company_id or carriers[0])
            body["applied_to"] = [item for item in carriers if item not in store.companies]
            body["kept_own"] = [item for item in carriers if item in store.companies]
            return body

    def _apply_default(self, store: AlgorithmStore) -> None:
        scenario = self.engine.scenario
        for company in scenario.companies:
            if company.kind == "carrier" and company.company_id not in store.companies:
                scenario = apply_algorithm(scenario, company.company_id, store.shared())
        self._use_scenario(scenario)

    def _use_scenario(self, scenario: Scenario) -> None:
        self.engine.scenario = scenario
        self.sim.generator.scenario = scenario

    def _company_settings_payload(self, company_id: str) -> dict[str, Any] | None:
        try:
            company = self.engine.scenario.find_company(company_id)
        except KeyError:
            return None
        patch = patch_from_company(self.engine.scenario, company_id)
        desired = {f"{company_id}-{index}" for index in range(1, company.fleet_size + 1)}
        pending = sorted(
            truck.truck_id
            for truck in self.engine.trucks.values()
            if truck.company_id == company_id and truck.truck_id not in desired
        )
        return {
            "id": company.company_id,
            "name": company.name,
            "kind": company.kind,
            "companies": [
                {"id": item.company_id, "name": item.name, "kind": item.kind, "color": item.color}
                for item in self.engine.scenario.companies
            ],
            "cities": [{"code": city.sim_code, "name": city.name} for city in self.engine.scenario.cities],
            "fleet_pending": pending,
            **patch.to_dict(),
        }

    def _remember(self) -> None:
        self._cargo_state = {cargo.cargo_id: cargo.state for cargo in self.sim.cargos.values()}
        self._offer_state = {offer.offer_id: offer.state for offer in self.sim.offers.values()}
        self._deals = set(self.sim.deals)
        self._ledger_seen = {entry.entry_id for entry in self.sim.ledger}
        self._truck_state = {truck.truck_id: _truck_mark(truck) for truck in self.engine.trucks.values()}
        self._bus_seen = set(self.sim.bus.messages)

    def _note_dialogs(self) -> None:
        """Старт диалога помечается временем симуляции первого сообщения и второй раз не пишется."""
        now = self.engine.clock.now
        for conversation in self.sim.bus.conversations.values():
            messages = self.sim.bus.messages_in(conversation.conversation_id)
            started = messages[0].sim_at if messages else None
            self.pulse.note_start(
                conversation.conversation_id,
                forwarder_id=conversation.forwarder_id,
                carrier_id=conversation.carrier_id,
                sim_at=now if started is None else started,
            )

    def _capture(self) -> None:
        self._note_dialogs()
        searched = {conversation.cargo_id for conversation in self.sim.bus.conversations.values()}
        for cargo in self.sim.cargos.values():
            previous = self._cargo_state.get(cargo.cargo_id)
            if previous == cargo.state:
                continue
            states = [cargo.state]
            if previous in {None, "new"} and cargo.state != "searching" and cargo.cargo_id in searched:
                states.insert(0, "searching")
            companies = list(cargo.visibility)
            if cargo.owner_company_id and cargo.owner_company_id not in companies:
                companies.append(cargo.owner_company_id)
            for state in states:
                self._append(
                    "cargo",
                    companies,
                    f"Груз {cargo.cargo_id} {self.sim._route(cargo.origin, cargo.dest)}: {label(state)}",
                    {
                        "cargo_id": cargo.cargo_id,
                        "state": state,
                        "previous": previous,
                        "origin": cargo.origin,
                        "dest": cargo.dest,
                        "price_rub": cargo.price_rub,
                        "shared": cargo.shared,
                        "owner": cargo.owner_company_id,
                    },
                )
                if state == "delivered":
                    self._delivered_rows[cargo.cargo_id] = self.journal[-1]
                    self._fill_delivery(cargo.cargo_id)
                previous = state
            self._cargo_state[cargo.cargo_id] = cargo.state
        for raise_ in self.sim.price_raises:
            raised = self.sim.cargos.get(raise_.cargo_id)
            if raised is None:
                continue
            companies = list(raised.visibility)
            if raised.owner_company_id and raised.owner_company_id not in companies:
                companies.append(raised.owner_company_id)
            self._append(
                "cargo",
                companies,
                f"Груз {raised.cargo_id} {self.sim._route(raised.origin, raised.dest)}: {_money(raise_.previous_rub)} → {_money(raise_.price_rub)} ₽",
                {
                    "cargo_id": raised.cargo_id,
                    "origin": raised.origin,
                    "dest": raised.dest,
                    "previous_price_rub": raise_.previous_rub,
                    "price_rub": raise_.price_rub,
                },
                sim_at=raise_.sim_at,
            )
        self.sim.price_raises.clear()
        for moment in self.sim.day_ends:
            self._append("clock", [], "Конец дня: диалоги прерваны", {"day_end": True}, sim_at=moment)
        self.sim.day_ends.clear()
        for row in self.sim.parameter_journal:
            if row.entry_id in self._parameter_seen:
                continue
            self._parameter_seen.add(row.entry_id)
            self._append(
                "parameters",
                [row.company_id],
                row.title(),
                row.detail(),
                sim_at=row.sim_at,
            )
        self._index_dialog_offers()
        for offer in self.sim.offers.values():
            if self._offer_state.get(offer.offer_id) == offer.state:
                continue
            closed = self.sim.closed_at.pop(offer.offer_id, None)
            if offer.state == "declined":
                self._group_decline(offer, sim_at=closed)
            else:
                self._write_offer(offer, sim_at=closed)
            self._offer_state[offer.offer_id] = offer.state
        for cargo_id, deal in self.sim.deals.items():
            if cargo_id in self._deals:
                continue
            title, detail = self._deal_entry(deal)
            self._append("deal", [deal.customer_id, deal.carrier_id], title, detail)
            self._deals.add(cargo_id)
        for entry in self.sim.ledger:
            if entry.entry_id in self._ledger_seen:
                continue
            self._ledger_seen.add(entry.entry_id)
            if entry.cargo_id in self._delivered_rows:
                self._fill_delivery(entry.cargo_id)
        for truck in self.engine.trucks.values():
            previous = self._truck_state.get(truck.truck_id)
            if previous == _truck_mark(truck):
                continue
            title, trip = _truck_journal(self.sim, truck, previous)
            self._append(
                "truck",
                [truck.company_id],
                title,
                {
                    "truck_id": truck.truck_id,
                    "state": truck.state,
                    "city": truck.city,
                    "cargo_id": truck.cargo_id,
                    "company_id": truck.company_id,
                    **trip,
                },
            )
            self._truck_state[truck.truck_id] = _truck_mark(truck)

    def _index_dialog_offers(self) -> None:
        """Первое и последнее предложение экспедитора в каждом диалоге; шина сообщений не удаляет."""
        messages = self.sim.bus.messages
        for message in islice(messages.values(), self._offers_read, None):
            envelope = message.envelope
            if not envelope or envelope.get("type") not in {"offer", "ask_price"} or message.sim_at is None:
                continue
            first_at = self._dialog_offers.get(message.conversation_id, (message.sim_at, None))[0]
            self._dialog_offers[message.conversation_id] = (first_at, envelope)
        self._offers_read = len(messages)

    def _fill_delivery(self, cargo_id: str) -> None:
        """Прибыль в записи «доставлен» — из sim.ledger; проводка из более позднего захвата дописывается в ту же запись."""
        entries = [entry for entry in self.sim.ledger if entry.cargo_id == cargo_id and entry.recognized]
        if not entries:
            return
        row = self._delivered_rows[cargo_id]
        base = row["title"].split(". Прибыль:")[0]
        row["title"] = f"{base}. Прибыль: " + ", ".join(
            f"{entry.company_id} {_money(entry.profit_rub)} ₽" for entry in entries
        )
        row["detail"]["deal_id"] = entries[0].deal_id
        carrier_rate = next((entry.cost_rub for entry in entries if entry.cost_kind == "carrier_rate"), None)
        if carrier_rate is not None:
            row["detail"]["carrier_rate_rub"] = carrier_rate
        row["detail"]["profit"] = [
            {
                "company_id": entry.company_id,
                "role": entry.role,
                "role_label": label(entry.role),
                "revenue_rub": entry.revenue_rub,
                "cost_rub": entry.cost_rub,
                "cost_kind": entry.cost_kind,
                "cost_label": label(entry.cost_kind),
                "profit_rub": entry.profit_rub,
            }
            for entry in entries
        ]
        extra = [entry.company_id for entry in entries if entry.company_id not in row["companies"]]
        row["companies"] = [*row["companies"], *extra]

    def _deal_entry(self, deal: Deal) -> tuple[str, dict[str, Any]]:
        """Перевозка: экспедитор → ТК и ставка ТК; свой парк: ТК и цена заказчика."""
        cargo = self.sim.cargos[deal.cargo_id]
        route = self.sim._route(cargo.origin, cargo.dest)
        price = rubles(deal.customer_price_rub or 0)
        detail: dict[str, Any] = {
            "deal_id": deal.deal_id,
            "kind": deal.kind,
            "cargo_id": deal.cargo_id,
            "origin": cargo.origin,
            "dest": cargo.dest,
        }
        if deal.pair_cargo_id:
            detail["pair_cargo_id"] = deal.pair_cargo_id
            if deal.pair_deal_id:
                detail["pair_deal_id"] = deal.pair_deal_id
        if deal.position_rub:
            # Оценка, а не деньги: в ставку и прибыль сделки поправка не входит.
            money = price if deal.kind == "own_fleet" or deal.carrier_rate_rub is None else rubles(deal.carrier_rate_rub)
            detail["position_rub"] = deal.position_rub
            detail["decision_rub"] = money + deal.position_rub
        if deal.kind == "own_fleet":
            detail.update(carrier_id=deal.carrier_id, truck_id=deal.truck_id, customer_price_rub=price)
            return (
                f"Сделка {deal.deal_id}: {deal.carrier_id} своим парком, {deal.cargo_id} {route}, {_money(price)} ₽",
                detail,
            )
        rate = rubles(deal.carrier_rate_rub if deal.carrier_rate_rub is not None else price)
        detail.update(
            forwarder_id=deal.customer_id,
            carrier_id=deal.carrier_id,
            truck_id=deal.truck_id,
            customer_price_rub=price,
            carrier_rate_rub=rate,
            margin_rub=price - rate,
            margin_pct=round((price - rate) / price * 100, 1) if price else None,
        )
        return (
            f"Сделка {deal.deal_id}: {deal.customer_id} → {deal.carrier_id}, {deal.cargo_id} {route}, {_money(rate)} ₽",
            detail,
        )

    def _write_offer(self, offer: Any, sim_at: datetime | None = None) -> None:
        reason = f" ({label(offer.reason)})" if offer.reason else ""
        first_at, last = self._dialog_offers.get(offer.conversation_id or "", (None, None))
        round_no = int(last["round"]) if last else offer.round
        if last and "rate_rub" in last:
            rate = last["rate_rub"]
        elif offer.rate_rub:
            rate = offer.rate_rub
        else:
            rate = offer.counter_rate_rub
        since = "" if first_at is None else f" (с {_when(first_at.isoformat())})"
        # Пока в диалоге не было ставки экспедитора — это запрос цены, в т.ч. после снятия quoted.
        kind = "Запрос цены" if offer.ask_price and not (last and last.get("type") == "offer") else "Предложение"
        rate_part = "" if rate is None else f" · {_money(rate)} ₽"
        self._append(
            "offer",
            [offer.forwarder_id, offer.carrier_id],
            f"{kind} {offer.forwarder_id} → {offer.carrier_id} · {offer.cargo_id} · раунд {round_no}"
            f"{rate_part}{since}: {label(offer.state)}{reason}",
            {
                "offer_id": offer.offer_id,
                "state": offer.state,
                "reason": offer.reason,
                "cargo_id": offer.cargo_id,
                "round": round_no,
                "first_sent_at": None if first_at is None else first_at.isoformat(),
                "rate_rub": rate,
                "truck_id": offer.truck_id,
                "forwarder_id": offer.forwarder_id,
                "carrier_id": offer.carrier_id,
                "conversation_id": offer.conversation_id,
            },
            thread=(offer.forwarder_id, offer.carrier_id, offer.cargo_id),
            sim_at=sim_at,
        )

    def _group_decline(self, offer: Any, sim_at: datetime | None = None) -> None:
        """Отказы одного раунда — одна строка. Первая остаётся на месте строки предложения."""
        individual = (offer.forwarder_id, offer.carrier_id, offer.cargo_id)
        group = ("decline", offer.forwarder_id, offer.cargo_id, str(offer.round))
        previous_id = self._thread_rows.pop(individual, None)
        if group not in self._thread_rows and previous_id is not None:
            self._thread_rows[group] = previous_id
        elif previous_id is not None:
            self.journal = [item for item in self.journal if item["id"] != previous_id]
        row = next((item for item in self.journal if item["id"] == self._thread_rows.get(group)), None)
        declines = list(row["detail"].get("declines", [])) if row else []
        if not any(item["carrier_id"] == offer.carrier_id for item in declines):
            declines.append({"carrier_id": offer.carrier_id, "reason": offer.reason})
        listed = ", ".join(f"{item['carrier_id']} ({label(item['reason'])})" for item in declines)
        carriers = [offer.forwarder_id, *(item["carrier_id"] for item in declines)]
        self._append(
            "offer",
            carriers,
            f"Отказы {offer.forwarder_id} · {offer.cargo_id} · раунд {offer.round}: {listed}",
            {
                "cargo_id": offer.cargo_id,
                "round": offer.round,
                "forwarder_id": offer.forwarder_id,
                "state": "declined",
                "declines": declines,
            },
            thread=group,
            sim_at=sim_at,
        )

    def _append(
        self,
        kind: str,
        companies: list[str],
        title: str,
        detail: dict[str, Any],
        sim_at: datetime | None = None,
        *,
        thread: tuple[str, ...] | None = None,
    ) -> None:
        moment = self.engine.clock.now if sim_at is None else sim_at
        if thread is not None:
            previous = self._thread_rows.get(thread)
            if previous is not None:
                for item in self.journal:
                    if item["id"] != previous:
                        continue
                    self._seq += 1
                    item["sim_at"] = moment.isoformat()
                    item["type"] = kind
                    item["companies"] = companies
                    item["title"] = title
                    item["detail"] = detail
                    return
        self._seq += 1
        if thread is not None:
            self._thread_rows[thread] = self._seq
        self.journal.append(
            {
                "id": self._seq,
                "sim_at": moment.isoformat(),
                "type": kind,
                "companies": companies,
                "title": title,
                "detail": detail,
            }
        )
        if len(self.journal) > self.system.journal_cap:
            self.journal = self.journal[-self.system.journal_cap :]


def _offer(queue: asyncio.Queue[dict[str, Any]], payload: dict[str, Any]) -> None:
    """Подписчику нужен только последний кадр: старый, если не забран, выбрасывается."""
    if queue.full():
        queue.get_nowait()
    queue.put_nowait(payload)


def _truck_cargo(truck: TruckRuntime) -> str | None:
    if truck.state == "in_transit":
        return truck.cargo_id
    if truck.state == "held":
        return truck.hold_cargo_id
    return None


def _truck_mark(truck: TruckRuntime) -> str:
    # Рейсы встык (выгрузка и сразу выезд к следующей погрузке) не меняют state, но это новая запись.
    return f"{truck.state}:{_truck_cargo(truck) or ''}"


def _truck_journal(sim: WorldSim, truck: TruckRuntime, previous: str | None = None) -> tuple[str, dict[str, Any]]:
    """Заголовок записи о машине и поля рейса для её карточки (коды городов).

    cargo_id в полях — груз, к карточке которого относится запись: текущий рейс, бронь
    или только что доставленный груз, если машина освободилась по окончании рейса.
    """
    scenario = sim.engine.scenario
    city = scenario.city(truck.city)
    cargo_id = _truck_cargo(truck)
    plan = sim.plans.get(cargo_id) if cargo_id else None
    cargo = sim.cargos.get(cargo_id) if cargo_id else None
    trip: dict[str, Any] = {}
    if plan is not None and cargo is not None:
        trip = {"origin": cargo.origin, "dest": cargo.dest}
        if plan.origin_city != cargo.origin:
            trip["empty_from"] = plan.origin_city
        if truck.state == "held":
            trip["hold_cargo_id"] = cargo_id
            trip["pickup_at"] = plan.load_start.isoformat()
    elif cargo_id:
        binding = next((item for item in truck.bindings if item.cargo_id == cargo_id), None)
        if binding is not None:
            trip = {"origin": binding.origin, "dest": binding.dest}
    if truck.state == "held":
        trip["cargo_id"] = cargo_id
    if truck.state == "free" and previous is not None and previous.startswith("in_transit:"):
        now = sim.engine.clock.now
        ended = [binding for binding in truck.bindings if binding.end <= now]
        if ended:
            trip["cargo_id"] = max(ended, key=lambda binding: binding.end).cargo_id
    title = truck_title(
        truck.truck_id,
        truck.state,
        city=city.name,
        city_in=city.name_in,
        origin=scenario.city(trip["origin"]).name if "origin" in trip else None,
        dest=scenario.city(trip["dest"]).name if "dest" in trip else None,
        empty_from=scenario.city(trip["empty_from"]).name if "empty_from" in trip else None,
        cargo_id=cargo_id,
        pickup=_when(trip.get("pickup_at")),
    )
    return title, trip
