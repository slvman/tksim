"""Цикл улучшения ТК1: архив, комментарии, стоп после трёх прогонов без роста.

Месяц симуляции здесь не крутится: прогоны подменены. Короткий живой прогон проверяет,
что месяцный исполнитель пишет свою базу и не включает дневного агента.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import sqlite3
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from tksim.agents.daily import DailyAgentError, company_numbers, format_param
from tksim.algorithm import default_document, parse_algorithm
from tksim.archive import (
    ARCHIVE_FORMAT,
    RESTART_MIN_DAYS,
    append_archive_comment,
    calendar_span_days,
    restart_worth_saving,
    restrict_to_company,
    save_archive,
)
from tksim.improve.__main__ import run as run_cli
from tksim.improve.client import API_PROXY, API_URL, DEFAULT_MODEL, OpenAIClient
from tksim.improve.loop import ImproveError, reserve_loop_dir, run_loop
from tksim.improve.prompt import build_improve_prompt
from tksim.improve.sim import (
    MonthRunner,
    RunRequest,
    RunResult,
    _run_until,
    _tk1_actions,
    add_months,
    scenario_with_settings,
)
from tksim.rates.provider import GapRateProvider
from tksim.scenario import load_scenario
from tksim.store.sqlite import Store
from tksim.web.algorithm import load_store, revision
from tksim.world.clock import MSK

COMPANY = "ТК1"


def test_scenario_month_is_longer_than_two_weeks() -> None:
    start = load_scenario().clock_start
    assert start == datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
    end = add_months(start, 1)
    assert end == datetime(2026, 12, 2, 8, 0, tzinfo=MSK)
    assert calendar_span_days(start, end) >= RESTART_MIN_DAYS
    assert restart_worth_saving(start, end)
    assert not restart_worth_saving(start, start + timedelta(days=13))
    assert restart_worth_saving(start, start + timedelta(days=14))
    assert add_months(datetime(2026, 1, 31, 8, 0, tzinfo=MSK), 1) == datetime(2026, 2, 28, 8, 0, tzinfo=MSK)


def test_save_archive_copies_log_and_settings(tmp_path: Path) -> None:
    start = datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
    end = start + timedelta(days=14)
    db = tmp_path / "work.sqlite"
    store = Store(db)
    store.create_run(
        run_id="run-restart",
        seed=4,
        scenario_hash="abc",
        sim_start=start,
        accel=60,
        bus_mode="local",
    )
    store.append_event("run-restart", 1, start, "note", {"company_id": COMPANY}, {"ok": True})
    settings = tmp_path / "settings"
    settings.mkdir()
    (settings / "company_settings.json").write_text("{}\n", encoding="utf-8")
    dest = tmp_path / "saved"
    save_archive(
        dest,
        archive_id="saved-1",
        reason="restart",
        seed=4,
        sim_start=start,
        sim_end=end,
        scenario_hash="abc",
        rates_label="тест",
        store=store,
        settings_dir=settings,
        companies={COMPANY: {"revenue_rub": 3, "cost_rub": 1, "profit_rub": 2}},
        comments=[{"kind": "run_result", "text": "итог"}],
    )
    store.close()
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == ARCHIVE_FORMAT
    assert manifest["reason"] == "restart"
    assert manifest["duration_days"] == 14
    assert manifest["settings"] == ["company_settings.json"]
    assert manifest["log"] == "log.sqlite"
    assert manifest["companies"][COMPANY]["profit_rub"] == 2
    assert (dest / "company_settings.json").read_text(encoding="utf-8") == "{}\n"
    assert db.is_file()
    with sqlite3.connect(dest / "log.sqlite") as conn:
        row = conn.execute("SELECT type, payload_json FROM event").fetchone()
    assert row is not None
    assert row[0] == "note"
    append_archive_comment(dest, {"kind": "stop", "text": "стоп"})
    updated = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert [item["kind"] for item in updated["comments"]] == ["run_result", "stop"]
    assert json.loads((dest / "comments.json").read_text(encoding="utf-8")) == updated["comments"]


def test_loop_stops_after_three_runs_without_growth(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    marker = src / "marker.txt"
    marker.write_text("не трогать", encoding="utf-8")
    (src / "company_settings.json").write_text("{}\n", encoding="utf-8")
    original = (src / "company_settings.json").read_bytes()
    document = default_document()
    (src / "carrier_algorithms.json").write_text(
        json.dumps({"default": document, "companies": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    default_revision = revision(parse_algorithm(document))
    runner = ScriptedRunner([10, 20, 15, 15, 14])
    client = ScriptedClient([_answer(concession_step=1.0)] * 4)
    result = run_loop(
        home,
        src,
        seed=4,
        patience=3,
        loop_id="loop-test",
        runner=runner,
        client=client,
    )
    assert result.status == "patience"
    assert result.runs == 5
    assert result.streak == 3
    assert result.best_run == 2
    assert result.best_profit_rub == 20
    assert runner.seeds == [4, 4, 4, 4, 4]
    assert runner.concession == [0.0, 1.0, 1.0, 1.0, 1.0]
    assert len(client.prompts) == 8
    assert sum(item["kind"] == "parameter_proposals" for item in result.comments) == 4
    kinds = [item["kind"] for item in result.comments]
    assert kinds.count("run_result") == 5
    assert kinds.count("change_effect") == 4
    assert kinds.count("settings_change") == 4
    assert kinds[-1] == "stop"
    assert "не вырос" in result.comments[-1]["text"]
    grown = next(item for item in result.comments if item["kind"] == "change_effect" and item["run"] == 2)
    assert grown["improved"] is True
    assert "вырос" in grown["text"]
    flat = next(item for item in result.comments if item["kind"] == "change_effect" and item["run"] == 4)
    assert flat["improved"] is False
    assert flat["streak"] == 2
    journal = [json.loads(line) for line in (result.directory / "comments.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [item["kind"] for item in journal] == kinds
    first = json.loads((result.directory / "archives" / "001" / "manifest.json").read_text(encoding="utf-8"))
    assert first["format"] == ARCHIVE_FORMAT
    assert first["reason"] == "improve"
    assert first["duration_days"] >= RESTART_MIN_DAYS
    assert first["seed"] == 4
    assert [item["kind"] for item in first["comments"]] == [
        "run_result",
        "settings_change",
        "parameter_proposals",
    ]
    last = json.loads((result.directory / "archives" / "005" / "manifest.json").read_text(encoding="utf-8"))
    assert [item["kind"] for item in last["comments"]] == ["run_result", "change_effect", "stop"]
    with sqlite3.connect(result.directory / "archives" / "001" / "log.sqlite") as conn:
        assert conn.execute("SELECT COUNT(*) FROM event").fetchone()[0] == 1
    note = json.loads((result.directory / "best" / "note.json").read_text(encoding="utf-8"))
    assert note == {"run": 2, "profit_rub": 20, "company_id": COMPANY}
    assert load_store(result.directory / "best" / "carrier_algorithms.json").companies[COMPANY].params.concession_step == 1.0
    stored = load_store(result.directory / "settings" / "carrier_algorithms.json")
    assert stored.default is not None
    assert revision(stored.default) == default_revision
    assert stored.companies[COMPANY].params.concession_step == 1.0
    assert marker.read_text(encoding="utf-8") == "не трогать"
    assert (src / "company_settings.json").read_bytes() == original
    live = Path(tempfile.gettempdir()) / "tksim-4.sqlite"
    assert all(path.resolve() != live.resolve() for path in result.directory.rglob("*.sqlite"))
    reloaded = scenario_with_settings(result.directory / "settings")
    assert reloaded.find_company(COMPANY).cost_rub_per_km == load_scenario().find_company(COMPANY).cost_rub_per_km


def test_growth_resets_the_streak(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    runner = ScriptedRunner([10, 8, 9])
    client = ScriptedClient([_answer(concession_step=1.0)] * 3)
    result = run_loop(
        home,
        src,
        patience=3,
        max_runs=3,
        loop_id="loop-reset",
        runner=runner,
        client=client,
    )
    assert result.status == "max_runs"
    assert result.streak == 0
    assert result.best_run == 1
    assert len(client.prompts) == 4
    effects = [item for item in result.comments if item["kind"] == "change_effect"]
    assert [item["improved"] for item in effects] == [False, True]
    assert effects[1]["streak"] == 0


def test_model_failure_does_not_invent_settings(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    before = load_scenario().find_company(COMPANY).cost_rub_per_km
    runner = ScriptedRunner([5, 5, 5, 5])
    client = Boom()
    result = run_loop(home, src, patience=3, loop_id="loop-fail", runner=runner, client=client)
    assert result.status == "patience"
    assert result.runs == 4
    assert result.streak == 3
    assert runner.profits == []
    assert client.called is True
    assert not (result.directory / "settings" / "carrier_algorithms.json").exists()
    assert scenario_with_settings(result.directory / "settings").find_company(COMPANY).cost_rub_per_km == before
    refused = [item for item in result.comments if item["kind"] == "settings_change"]
    assert len(refused) == 3
    assert refused[0]["applied"] is False
    assert "не менялись" in refused[0]["text"]
    assert "нет ключа" in refused[0]["reasoning"]
    assert result.comments[-1]["kind"] == "stop"
    assert "не выросла" in result.comments[-1]["text"]


def test_cost_field_in_the_answer_is_rejected(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    before = load_scenario().find_company(COMPANY).cost_rub_per_km
    payload = json.loads(_answer())
    payload["cost_rub_per_km"] = 1
    bad = json.dumps(payload)
    runner = ScriptedRunner([5, 5, 5, 5])
    result = run_loop(
        home,
        src,
        loop_id="loop-cost",
        runner=runner,
        client=ScriptedClient([bad, bad, bad]),
    )
    assert result.status == "patience"
    assert result.runs == 4
    assert result.streak == 3
    assert scenario_with_settings(result.directory / "settings").find_company(COMPANY).cost_rub_per_km == before
    assert not (result.directory / "settings" / "carrier_algorithms.json").exists()
    assert any(item.get("reasoning") == "неверная форма ответа" for item in result.comments)


def test_prompt_shows_tk1_only_and_forbids_invented_rates(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    company = load_scenario().find_company(COMPANY)
    client = ScriptedClient([_answer(concession_step=1.0)])
    result = run_loop(
        home,
        src,
        max_runs=2,
        loop_id="loop-prompt",
        runner=ScriptedRunner([123_456, 1]),
        client=client,
    )
    assert result.runs == 2
    assert len(client.prompts) == 2
    prompt = client.prompts[0]
    assert client.formats[1]["json_schema"]["name"] == "tk1_parameter_ideas"
    assert "123456" in prompt
    assert "₽/км не выдумываются" in prompt
    assert format_param(company.cost_rub_per_km or 0) in prompt
    assert "ТК2" not in prompt
    assert "ТК3" not in prompt
    required = client.formats[0]["json_schema"]["schema"]["required"]
    assert "cost_rub_per_km" not in required
    assert "empty_cost_rub_per_km" not in required
    assert "reasoning" in required


def test_runner_refuses_the_live_dashboard_database(tmp_path: Path) -> None:
    request = RunRequest(
        seed=4,
        settings_dir=tmp_path,
        log_path=Path(tempfile.gettempdir()) / "tksim-4.sqlite",
        horizon=load_scenario().clock_start,
        run_id="nope",
    )
    with pytest.raises(RuntimeError, match="живого"):
        MonthRunner(GapRateProvider()).run(request)


def test_short_run_archives_without_the_daily_agent(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    start = load_scenario().clock_start
    # Через ночь: прогон режется по суткам и всё равно доходит до горизонта.
    horizon = start + timedelta(hours=25)
    client = Boom()
    result = run_loop(
        home,
        src,
        seed=4,
        horizon=horizon,
        max_runs=1,
        loop_id="loop-short",
        runner=MonthRunner(GapRateProvider()),
        client=client,
    )
    assert result.status == "max_runs"
    assert result.runs == 1
    assert client.called is False
    manifest = json.loads((result.directory / "archives" / "001" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == ARCHIVE_FORMAT
    assert manifest["duration_days"] == 1
    assert manifest["duration_days"] < RESTART_MIN_DAYS
    assert datetime.fromisoformat(manifest["sim_end"]) == horizon
    assert manifest["companies"][COMPANY]["profit_rub"] == result.best_profit_rub
    with sqlite3.connect(result.directory / "archives" / "001" / "log.sqlite") as conn:
        kinds = [row[0] for row in conn.execute("SELECT type FROM event")]
    assert "daily_parameters" not in kinds
    assert (result.directory / "comments.jsonl").is_file()
    with sqlite3.connect(result.directory / "archives" / "001" / "log.sqlite") as conn:
        accel = conn.execute("SELECT accel FROM run").fetchone()
    assert accel is not None
    assert accel[0] == max(load_scenario().speed.presets)
    assert load_scenario().speed.default_local == 60


def test_loop_speed_ignores_saved_dashboard_default(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    (src / "system_settings.json").write_text(
        json.dumps({"speed": {"default_local": 60}}, ensure_ascii=False),
        encoding="utf-8",
    )
    original = (src / "system_settings.json").read_bytes()
    start = load_scenario().clock_start
    result = run_loop(
        home,
        src,
        seed=4,
        horizon=start + timedelta(minutes=30),
        max_runs=1,
        loop_id="loop-speed",
        runner=MonthRunner(GapRateProvider()),
        client=Boom(),
    )
    assert result.status == "max_runs"
    with sqlite3.connect(result.directory / "archives" / "001" / "log.sqlite") as conn:
        accel = conn.execute("SELECT accel FROM run").fetchone()
    assert accel is not None
    assert accel[0] == 3600
    assert (src / "system_settings.json").read_bytes() == original
    saved = (result.directory / "settings" / "system_settings.json").read_text(encoding="utf-8")
    assert json.loads(saved)["speed"]["default_local"] == 60


def test_day_end_horizon_does_not_open_the_next_morning(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    start = load_scenario().clock_start
    horizon = start.replace(hour=18)
    result = run_loop(
        home,
        src,
        seed=4,
        horizon=horizon,
        max_runs=1,
        loop_id="loop-horizon",
        runner=MonthRunner(GapRateProvider()),
        client=Boom(),
    )
    manifest = json.loads((result.directory / "archives" / "001" / "manifest.json").read_text(encoding="utf-8"))
    assert datetime.fromisoformat(manifest["sim_end"]) == horizon


def test_failed_run_removes_its_database(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)

    class _Die:
        def run(self, request: RunRequest) -> tuple[RunResult, Store]:
            store = Store(request.log_path)
            store.close()
            raise RuntimeError("сбой прогона")

    with pytest.raises(RuntimeError, match="сбой прогона"):
        run_loop(home, src, max_runs=1, loop_id="loop-die", runner=_Die(), client=Boom())
    assert not (home / "loop-die" / "archives" / "001").exists()


def test_remote_disconnect_is_a_model_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "secret-token-value")

    def broken(request: urllib.request.Request, timeout: float = 0, context: object = None) -> object:
        del request, timeout, context
        raise http.client.RemoteDisconnected("closed")

    monkeypatch.setattr("tksim.improve.client._urlopen", broken)
    src, home = _dirs(tmp_path)
    result = run_loop(home, src, loop_id="loop-drop", runner=ScriptedRunner([5, 5, 5, 5]), client=OpenAIClient())
    assert result.status == "patience"
    assert result.runs == 4
    assert result.streak == 3
    assert any(item.get("reasoning") == "обрыв ответа" for item in result.comments)
    state = json.loads((result.directory / "loop.json").read_text(encoding="utf-8"))
    assert state["status"] == "patience"


def test_day_end_horizon_settles_without_morning(tmp_path: Path) -> None:
    from tksim.sim.runner import WorldSim
    from tksim.world.engine import WorldEngine

    start = load_scenario().clock_start
    horizon = start.replace(hour=18)
    engine = WorldEngine(load_scenario(), seed=4, db_path=tmp_path / "day.sqlite", bus_mode="local")
    sim = WorldSim(engine, GapRateProvider(), seed=4)
    _run_until(sim, horizon, None)
    assert sim.engine.clock.now == horizon
    assert horizon in sim.day_ends
    assert any(entry.cost_kind == "fixed_day" and entry.company_id == COMPANY for entry in sim.ledger)
    engine.store.close()


def test_failed_filter_removes_the_unredacted_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, home = _dirs(tmp_path)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("фильтр")

    monkeypatch.setattr("tksim.improve.loop.restrict_to_company", boom)
    with pytest.raises(sqlite3.OperationalError):
        run_loop(
            home,
            src,
            max_runs=1,
            loop_id="loop-filter",
            runner=ScriptedRunner([3]),
            client=Boom(),
        )
    assert not (home / "loop-filter" / "archives" / "001").exists()


def test_bad_timeout_does_not_start_a_run(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    runner = ScriptedRunner([1])
    for value in ("-1", "nan", "inf", "0"):
        code = run_cli(
            ["--home", str(home), "--settings", str(src), "--timeout", value, "--max-runs", "1"],
            runner=runner,
            client=Boom(),
        )
        assert code == 1
    assert runner.profits == [1]
    assert list(home.iterdir()) == []


def test_archive_keeps_the_rates_file(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    snapshot = tmp_path / "average_prices_2026-11-01.json"
    snapshot.write_bytes(b'{"captured_on":"2026-11-01"}\n')
    provider = GapRateProvider()
    provider.source_path = snapshot
    start = load_scenario().clock_start
    result = run_loop(
        home,
        src,
        seed=4,
        horizon=start + timedelta(minutes=30),
        max_runs=1,
        loop_id="loop-rates",
        runner=MonthRunner(provider),
        client=Boom(),
    )
    archive = result.directory / "archives" / "001"
    stored = (archive / "rates.json").read_bytes()
    assert stored == snapshot.read_bytes()
    manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["rates_sha256"] == hashlib.sha256(stored).hexdigest()
    assert manifest["rates_file"] == "rates.json"


def test_cli_exit_codes(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    other = tmp_path / "home-fail"
    other.mkdir()
    assert (
        run_cli(
            ["--home", str(home), "--settings", str(src), "--max-runs", "1", "--seed", "7"],
            runner=ScriptedRunner([4]),
            client=Boom(),
        )
        == 0
    )
    assert (
        run_cli(
            ["--home", str(other), "--settings", str(src), "--patience", "3"],
            runner=ScriptedRunner([4, 4, 4, 4]),
            client=Boom(),
        )
        == 0
    )


def test_incomplete_read_stops_as_a_model_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "secret-token-value")

    class _Body:
        def read(self) -> bytes:
            raise http.client.IncompleteRead(partial=b"")

        def __enter__(self) -> _Body:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    def broken(request: urllib.request.Request, timeout: float = 0, context: object = None) -> _Body:
        del request, timeout, context
        return _Body()

    monkeypatch.setattr("tksim.improve.client._urlopen", broken)
    src, home = _dirs(tmp_path)
    runner = ScriptedRunner([5, 5, 5, 5])
    result = run_loop(home, src, loop_id="loop-cut", runner=runner, client=OpenAIClient())
    assert result.status == "patience"
    assert result.runs == 4
    assert result.streak == 3
    assert runner.profits == []
    assert result.comments[-1]["kind"] == "stop"
    assert "не выросла" in result.comments[-1]["text"]
    assert any(item.get("reasoning") == "обрыв ответа" for item in result.comments)
    assert "secret-token-value" not in json.dumps(result.comments, ensure_ascii=False)
    state = json.loads((result.directory / "loop.json").read_text(encoding="utf-8"))
    assert state["status"] == "patience"
    assert any(item["kind"] == "settings_change" and item["applied"] is False for item in result.comments)


def test_two_loops_started_together_get_different_directories(tmp_path: Path) -> None:
    moment = datetime(2026, 12, 6, 22, 56, tzinfo=MSK)
    first, name_a = reserve_loop_dir(tmp_path, None, now=moment)
    second, name_b = reserve_loop_dir(tmp_path, None, now=moment)
    assert name_a != name_b
    assert first.is_dir() and second.is_dir()
    assert name_a.startswith("loop-20261206-225600-")
    with pytest.raises(ImproveError, match="уже есть"):
        reserve_loop_dir(tmp_path, name_a)
    src, home = _dirs(tmp_path)
    left = run_loop(home, src, max_runs=1, runner=ScriptedRunner([1]), client=Boom())
    right = run_loop(home, src, max_runs=1, runner=ScriptedRunner([1]), client=Boom())
    assert left.directory != right.directory
    assert (left.directory / "archives" / "001" / "log.sqlite").is_file()
    assert (right.directory / "archives" / "001" / "log.sqlite").is_file()


def test_long_horizon_is_not_cut_at_400_days() -> None:
    start = datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
    horizon = start + timedelta(days=401)
    sim = _ClockSim(start)
    _run_until(sim, horizon, None)  # type: ignore[arg-type]
    assert sim.engine.clock.now == horizon
    stuck = _ClockSim(start, advance=False)
    with pytest.raises(RuntimeError, match="did not reach the horizon"):
        _run_until(stuck, start + timedelta(days=2), None)  # type: ignore[arg-type]


def test_prompt_and_archive_keep_only_what_tk1_saw(tmp_path: Path) -> None:
    hidden = "C-HIDDEN"
    seen = "C-SEEN"
    actions = _tk1_actions(_view_sim(seen, hidden), {"profit_rub": 10, "revenue_rub": 20, "cost_rub": 10})
    blob = json.dumps(actions, ensure_ascii=False)
    assert seen in blob
    assert hidden not in blob
    assert "ТК2" not in blob
    assert actions["loaded_km"] == 10
    assert "Эксп1" in blob
    assert "Готов от 100" in blob
    assert "чужой журнал" not in blob
    company = load_scenario().find_company(COMPANY)
    prompt = build_improve_prompt(
        company,
        actions=actions,
        history=[],
        sim_start=load_scenario().clock_start,
        sim_end=load_scenario().clock_start,
    )
    assert hidden not in prompt
    assert "ТК2" not in prompt
    assert "Общей доски нет" in prompt

    start = datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
    db = tmp_path / "work.sqlite"
    store = Store(db)
    store.create_run(
        run_id="run-view",
        seed=4,
        scenario_hash="abc",
        sim_start=start,
        accel=3600,
        bus_mode="local",
    )
    store.append_event("run-view", 1, start, "note", {"company_id": "ТК2"}, {"cargo_id": hidden})
    store.append_event("run-view", 2, start, "note", {"company_id": COMPANY, "cargo_id": seen}, {})
    store.conn.execute(
        """
        INSERT INTO ledger_entry (
            run_id, entry_id, company_id, deal_id, cargo_id, role,
            revenue_rub, cost_rub, profit_rub, cost_kind, sim_at
        ) VALUES ('run-view', 'L2', 'ТК2', 'D', ?, 'carrier', 1, 1, 0, 'run_cost', ?)
        """,
        (hidden, start.isoformat()),
    )
    store.conn.commit()
    settings = tmp_path / "settings"
    settings.mkdir()
    (settings / "company_settings.json").write_text(
        json.dumps({COMPANY: {"home": "Москва"}, "ТК2": {"home": "Волгоград"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (settings / "forwarder_algorithms.json").write_text("{}\n", encoding="utf-8")
    (settings / "carrier_algorithms.json").write_text(
        json.dumps({"default": None, "companies": {COMPANY: {"id": "tk1"}, "ТК2": {"id": "tk2"}}}),
        encoding="utf-8",
    )
    dest = tmp_path / "saved"
    save_archive(
        dest,
        archive_id="saved-view",
        reason="improve",
        seed=4,
        sim_start=start,
        sim_end=start + timedelta(days=30),
        scenario_hash="abc",
        rates_label="тест",
        store=store,
        settings_dir=settings,
        companies={COMPANY: {"revenue_rub": 1, "cost_rub": 1, "profit_rub": 0}, "ТК2": {"revenue_rub": 9, "cost_rub": 9, "profit_rub": 0}},
    )
    store.close()
    restrict_to_company(
        dest,
        COMPANY,
        other_companies=("ТК2", "Эксп1"),
        visible_cargo_ids=(seen,),
        visible_truck_ids=(),
    )
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert list(manifest["companies"]) == [COMPANY]
    assert "forwarder_algorithms.json" not in manifest["settings"]
    assert not (dest / "forwarder_algorithms.json").exists()
    companies = json.loads((dest / "company_settings.json").read_text(encoding="utf-8"))
    assert list(companies) == [COMPANY]
    schemes = json.loads((dest / "carrier_algorithms.json").read_text(encoding="utf-8"))
    assert list(schemes["companies"]) == [COMPANY]
    with sqlite3.connect(dest / "log.sqlite") as conn:
        rows = conn.execute("SELECT refs_json, payload_json FROM event").fetchall()
        ledgers = [row[0] for row in conn.execute("SELECT company_id FROM ledger_entry")]
    dumped = json.dumps(rows, ensure_ascii=False)
    assert ledgers == []
    assert hidden not in dumped
    assert seen in dumped


def test_parameter_proposals_stay_comments(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    client = ScriptedClient([_answer(concession_step=1.0)])
    result = run_loop(
        home,
        src,
        max_runs=2,
        loop_id="loop-ideas",
        runner=ScriptedRunner([7, 8]),
        client=client,
    )
    assert any(item and "список предложений" in item for item in client.systems)
    ideas = [item for item in result.comments if item["kind"] == "parameter_proposals"]
    assert len(ideas) == 1
    assert ideas[0]["applied"] is False
    assert ideas[0]["proposals"][0]["name"] == "потолок простоя"
    assert "не применены" in ideas[0]["text"]
    stored = (result.directory / "settings" / "carrier_algorithms.json").read_text(encoding="utf-8")
    assert "потолок простоя" not in stored
    assert load_store(result.directory / "settings" / "carrier_algorithms.json").companies[COMPANY].params.concession_step == 1.0


def test_openai_client_uses_the_top_model_and_hides_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(DailyAgentError, match="нет ключа"):
        OpenAIClient().complete("привет", {"type": "json_schema"})

    monkeypatch.setenv("OPENAI_API_KEY", "secret-token-value")
    seen: dict[str, Any] = {}

    def fail(request: urllib.request.Request, timeout: float = 0, context: object = None) -> object:
        del context
        seen["calls"] = int(seen.get("calls", 0)) + 1
        seen["timeout"] = timeout
        seen["url"] = request.full_url
        body = request.data
        assert isinstance(body, bytes)
        seen["body"] = json.loads(body.decode("utf-8"))
        raise urllib.error.URLError("нет сети")

    monkeypatch.setattr("tksim.improve.client._urlopen", fail)
    with pytest.raises(DailyAgentError, match="ошибка API") as caught:
        OpenAIClient().complete("привет", {"type": "json_schema", "json_schema": {}})
    assert "secret-token-value" not in str(caught.value)
    assert seen["url"] == API_URL
    assert seen["body"]["model"] == DEFAULT_MODEL
    assert seen["calls"] == 1
    assert seen["timeout"] == 600
    assert seen["body"]["max_completion_tokens"] == 4000
    assert "max_tokens" not in seen["body"]
    assert "temperature" not in seen["body"]
    assert "stream" not in seen["body"]
    assert seen["body"]["messages"][0]["content"].startswith("Отвечай только JSON")


class _Chat:
    def __init__(self, content: str) -> None:
        self._raw = json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _Chat:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def test_socket_timeout_is_retried_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "secret-token-value")
    calls = {"n": 0}

    def flaky(request: urllib.request.Request, timeout: float = 0, context: object = None) -> _Chat:
        del request, context
        calls["n"] += 1
        assert timeout == 600
        if calls["n"] == 1:
            raise TimeoutError("timed out")
        return _Chat('{"ok": 1}')

    monkeypatch.setattr("tksim.improve.client._urlopen", flaky)
    assert OpenAIClient().complete("привет", {"type": "json_schema"}) == '{"ok": 1}'
    assert calls["n"] == 2


def test_socket_timeout_stops_after_one_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "secret-token-value")
    calls = {"n": 0}

    def stalled(request: urllib.request.Request, timeout: float = 0, context: object = None) -> object:
        del request, timeout, context
        calls["n"] += 1
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr("tksim.improve.client._urlopen", stalled)
    with pytest.raises(DailyAgentError, match="^таймаут$") as caught:
        OpenAIClient().complete("привет", {"type": "json_schema"})
    assert calls["n"] == 2
    assert "secret-token-value" not in str(caught.value)
    calls["n"] = 0
    with pytest.raises(DailyAgentError, match="^таймаут$"):
        OpenAIClient(retries=0).complete("привет", {"type": "json_schema"})
    assert calls["n"] == 1


def test_openai_requests_use_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "secret-token-value")
    seen: dict[str, Any] = {}

    class _Opener:
        def open(self, request: urllib.request.Request, timeout: float | None = None) -> object:
            del request, timeout
            raise urllib.error.URLError("нет сети")

    def build(*handlers: object) -> _Opener:
        for handler in handlers:
            proxies = getattr(handler, "proxies", None)
            if isinstance(proxies, dict):
                seen["proxies"] = dict(proxies)
        return _Opener()

    monkeypatch.setattr(urllib.request, "build_opener", build)
    with pytest.raises(DailyAgentError, match="ошибка API") as caught:
        OpenAIClient().complete("привет", {"type": "json_schema", "json_schema": {}})
    assert "secret-token-value" not in str(caught.value)
    assert seen["proxies"] == {"http": API_PROXY, "https": API_PROXY}


class _ClockBox:
    def __init__(self, now: datetime) -> None:
        self.now = now


class _DayScenario:
    day_start = time(8, 0)
    day_end = time(18, 0)


class _ClockEngine:
    def __init__(self, now: datetime) -> None:
        self.clock = _ClockBox(now)
        self.scenario = _DayScenario()


class _ClockSim:
    def __init__(self, now: datetime, *, advance: bool = True) -> None:
        self.engine = _ClockEngine(now)
        self.advance = advance

    def run_until(self, target: datetime) -> None:
        if self.advance:
            self.engine.clock.now = target


class ScriptedRunner:
    def __init__(self, profits: list[int]) -> None:
        self.profits = list(profits)
        self.seeds: list[int] = []
        self.concession: list[float] = []

    def run(self, request: RunRequest) -> tuple[RunResult, Store]:
        live = Path(tempfile.gettempdir()) / f"tksim-{request.seed}.sqlite"
        if request.log_path.resolve() == live.resolve():
            raise AssertionError("прогон открыл базу дашборда")
        scenario = scenario_with_settings(request.settings_dir)
        self.seeds.append(request.seed)
        self.concession.append(float(scenario.find_company(COMPANY).flow.params.concession_step))
        profit = self.profits.pop(0)
        store = Store(request.log_path)
        store.create_run(
            run_id=request.run_id,
            seed=request.seed,
            scenario_hash=scenario.scenario_hash,
            sim_start=scenario.clock_start,
            accel=60,
            bus_mode="local",
        )
        store.append_event(request.run_id, 1, scenario.clock_start, "scripted", {}, {"profit_rub": profit})
        companies = {
            company.company_id: {"revenue_rub": 0, "cost_rub": 0, "profit_rub": 0} for company in scenario.companies
        }
        companies[COMPANY] = {"revenue_rub": profit, "cost_rub": 0, "profit_rub": profit}
        return (
            RunResult(
                sim_start=scenario.clock_start,
                sim_end=request.horizon,
                scenario_hash=scenario.scenario_hash,
                rates_label="тест",
                companies=companies,
                actions={
                    "profit_rub": profit,
                    "deals": 2,
                    "loaded_km": 100,
                    "empty_km": 5,
                    "offer_states": {"declined": 1},
                    "messages": [{"text": "Отказ: низкая ставка."}],
                },
            ),
            store,
        )


class ScriptedClient:
    def __init__(self, texts: list[str]) -> None:
        self.texts = list(texts)
        self.prompts: list[str] = []
        self.formats: list[dict[str, Any]] = []
        self.systems: list[str | None] = []

    def complete(
        self,
        prompt: str,
        response_format: dict[str, Any] | None = None,
        system: str | None = None,
    ) -> str:
        self.systems.append(system)
        self.prompts.append(prompt)
        self.formats.append({} if response_format is None else response_format)
        name = ""
        if response_format is not None:
            schema = response_format.get("json_schema")
            if isinstance(schema, dict):
                raw_name = schema.get("name")
                name = raw_name if isinstance(raw_name, str) else ""
        if name == "tk1_parameter_ideas":
            return json.dumps(
                {
                    "proposals": [{"name": "потолок простоя", "why": "реже ждать в тупике"}],
                    "reasoning": "Список, числа схемы не меняю.",
                },
                ensure_ascii=False,
            )
        if not self.texts:
            raise AssertionError("лишний вызов модели")
        return self.texts.pop(0)


class Boom:
    def __init__(self) -> None:
        self.called = False

    def complete(
        self,
        prompt: str,
        response_format: dict[str, Any] | None = None,
        system: str | None = None,
    ) -> str:
        del prompt, response_format, system
        self.called = True
        raise DailyAgentError("нет ключа OPENAI_API_KEY")


def _answer(**overrides: float) -> str:
    payload: dict[str, Any] = {}
    for number in company_numbers(load_scenario().find_company(COMPANY)):
        value = overrides.get(number.key, number.value)
        payload[number.key] = int(value) if number.integer else value
    payload["reasoning"] = "Тестовая правка шага уступки."
    return json.dumps(payload)


def _view_sim(seen: str, hidden: str) -> Any:
    from types import SimpleNamespace

    class _Names:
        def city(self, code: str) -> SimpleNamespace:
            return SimpleNamespace(name=code)

    cargos = {
        seen: SimpleNamespace(cargo_id=seen, visibility=(COMPANY, "Эксп1"), origin="msk", dest="kzn", shared=False),
        hidden: SimpleNamespace(cargo_id=hidden, visibility=("ТК2",), origin="vrn", dest="kzn", shared=True),
    }
    offers = {
        "o1": SimpleNamespace(
            offer_id="o1",
            carrier_id=COMPANY,
            cargo_id=seen,
            state="quoted",
            reason=None,
            rate_rub=100,
            counter_rate_rub=None,
            forwarder_id="Эксп1",
        ),
        "o-hidden": SimpleNamespace(
            offer_id="o-hidden",
            carrier_id=COMPANY,
            cargo_id=hidden,
            state="declined",
            reason="low_rate",
            rate_rub=1,
            counter_rate_rub=None,
            forwarder_id="Эксп1",
        ),
    }
    messages = {
        "d1": [
            SimpleNamespace(sender="Эксп1", text="Готов от 100 ₽.", sim_at=None),
            SimpleNamespace(sender=COMPANY, text="Отказ.", sim_at=None),
        ],
        "d2": [SimpleNamespace(sender="ТК2", text="чужой журнал", sim_at=None)],
    }
    bus = SimpleNamespace(
        conversations={
            "d1": SimpleNamespace(conversation_id="d1", cargo_id=seen, forwarder_id="Эксп1", carrier_id=COMPANY),
            "d2": SimpleNamespace(conversation_id="d2", cargo_id=hidden, forwarder_id="Эксп2", carrier_id="ТК2"),
        },
        messages_in=lambda cid: messages.get(cid, []),
    )
    opened = datetime(2026, 11, 2, 8, 0, tzinfo=MSK)
    noon = datetime(2026, 11, 2, 12, 0, tzinfo=MSK)
    later = datetime(2026, 11, 2, 16, 0, tzinfo=MSK)
    engine = SimpleNamespace(
        scenario=_Names(),
        clock=SimpleNamespace(now=noon),
        trucks={
            "ТК1-1": SimpleNamespace(truck_id="ТК1-1", company_id=COMPANY),
            "ТК2-1": SimpleNamespace(truck_id="ТК2-1", company_id="ТК2"),
        },
        retired_trucks={},
    )
    return SimpleNamespace(
        offers=offers,
        cargos=cargos,
        _elapsed=lambda start, end: int((end - start).total_seconds()),
        plans={
            "a": SimpleNamespace(
                truck_id="ТК1-1",
                loaded_km=10,
                deadhead_km=1,
                depart_at=opened,
                arrive_pickup=opened,
                load_end=opened,
                arrive_dest=datetime(2026, 11, 2, 10, 0, tzinfo=MSK),
            ),
            "b": SimpleNamespace(truck_id="ТК2-1", loaded_km=99, deadhead_km=99),
            "later": SimpleNamespace(
                truck_id="ТК1-1",
                loaded_km=100,
                deadhead_km=40,
                depart_at=later,
                arrive_pickup=later,
                load_end=later,
                arrive_dest=datetime(2026, 11, 2, 18, 0, tzinfo=MSK),
            ),
        },
        deals={"d": SimpleNamespace(carrier_id=COMPANY, customer_id="Эксп1", cargo_id=seen, pair_cargo_id=None)},
        bus=bus,
        engine=engine,
    )


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "settings"
    home = tmp_path / "home"
    src.mkdir()
    home.mkdir()
    return src, home
