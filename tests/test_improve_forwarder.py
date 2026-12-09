"""Цикл улучшения Эксп1: свой каталог, числа его схемы, стоп по признанной прибыли.

Месяц симуляции здесь не крутится: прогоны подменены. Короткий живой прогон проверяет
скорость и выключенный дневной агент. Модель не вызывается.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tksim.agents.daily import DailyAgentError
from tksim.algorithm import DEFAULT_ALGORITHM as CARRIER_DEFAULT
from tksim.algorithm import AlgorithmError
from tksim.archive import restrict_to_company, save_archive
from tksim.forwarder_algorithm import DEFAULT_ALGORITHM, with_numbers
from tksim.improve.forwarder_loop import COMPANY_ID, default_loop_root, run_loop
from tksim.improve.forwarder_main import run as run_cli
from tksim.improve.forwarder_prompt import (
    inherited_numbers,
    parse_patch,
    scheme_outline,
    values_map,
)
from tksim.improve.loop import default_loop_root as carrier_loop_root
from tksim.improve.sim import MonthRunner, RunRequest, RunResult, _company_actions, scenario_with_settings
from tksim.rates.provider import GapRateProvider
from tksim.scenario import load_scenario
from tksim.store.sqlite import Store
from tksim.web.algorithm import AlgorithmStore
from tksim.web.algorithm import revision as carrier_revision
from tksim.web.algorithm import write_store as write_carrier
from tksim.web.forwarder_algorithm import ForwarderStore, load_store, write_store
from tksim.world.clock import MSK

COMPANY = COMPANY_ID
START = datetime(2026, 11, 2, 8, 0, tzinfo=MSK)


def test_home_is_separate_from_the_carrier_loop() -> None:
    assert default_loop_root().name == "improve-forwarder"
    assert default_loop_root() != carrier_loop_root()


def test_builtin_scheme_has_its_numbers() -> None:
    company = load_scenario().find_company(COMPANY)
    numbers = values_map(company)
    assert len(numbers) == 18
    assert numbers["reply_reserve_min"] == 0
    assert numbers["low_rate_carriers"] == 1
    assert numbers["first_ask_limit"] == 0
    assert numbers["cargo_margin__desired"] == company.policy.margin_pct
    assert numbers["step_counter__over"] == 10
    outline = scheme_outline(company)
    assert "cargo_margin__desired" in outline
    assert "cost_rub_per_km" not in outline


def test_same_value_stays_empty_and_a_new_one_is_stored() -> None:
    company = load_scenario().find_company(COMPANY)
    flow = company.forwarder_flow
    inherited = inherited_numbers(company)
    same = dict(values_map(company))
    kept = with_numbers(flow, same, inherited)
    assert kept.edges == flow.edges
    assert [node.node_id for node in kept.nodes] == [node.node_id for node in flow.nodes]
    assert kept.node("cargo_margin") is not None
    assert kept.node("cargo_margin").param("desired") is None  # type: ignore[union-attr]
    changed = with_numbers(flow, {**same, "cargo_margin__desired": 12}, inherited)
    assert changed.node("cargo_margin").param("desired") == 12  # type: ignore[union-attr]
    assert changed.node("cargo_margin").param("lift") is None  # type: ignore[union-attr]
    with pytest.raises(AlgorithmError):
        with_numbers(flow, {**same, "cargo_margin__desired": -1}, inherited)


def test_bad_patch_does_not_change_numbers() -> None:
    company = load_scenario().find_company(COMPANY)
    assert parse_patch("", company) == "пустой ответ"
    payload = values_map(company)
    payload["лишнее"] = 1
    payload["reasoning"] = "текст"
    assert parse_patch(json.dumps(payload), company) == "неверная форма ответа"


def test_loop_stops_after_three_runs_without_growth(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    _seed(src)
    source_forwarder = (src / "forwarder_algorithms.json").read_bytes()
    source_carrier = (src / "carrier_algorithms.json").read_bytes()
    default_revision = carrier_revision(DEFAULT_ALGORITHM)
    other_revision = default_revision
    runner = ScriptedRunner([10, 20, 15, 15, 14])
    client = ScriptedClient([_answer(cargo_margin__desired=12)] * 4)
    result = run_loop(
        home,
        src,
        seed=4,
        patience=3,
        loop_id="loop-exp",
        runner=runner,
        client=client,
    )
    assert result.status == "patience"
    assert result.runs == 5
    assert result.streak == 3
    assert result.best_run == 2
    assert result.best_profit_rub == 20
    assert runner.seeds == [4, 4, 4, 4, 4]
    assert runner.desired == [15, 12, 12, 12, 12]
    assert len(client.prompts) == 8
    assert client.formats[0]["json_schema"]["name"] == "exp1_scheme_numbers"
    assert client.formats[1]["json_schema"]["name"] == "exp1_parameter_ideas"
    assert "cost_rub_per_km" not in client.formats[0]["json_schema"]["schema"]["required"]
    assert client.systems[0] is not None and "Эксп1" in client.systems[0]
    assert "₽/км" in client.prompts[0]
    assert "75" not in client.prompts[0]
    kinds = [item["kind"] for item in result.comments]
    assert kinds.count("run_result") == 5
    assert kinds.count("change_effect") == 4
    assert kinds.count("settings_change") == 4
    assert sum(item["kind"] == "parameter_proposals" for item in result.comments) == 4
    assert kinds[-1] == "stop"
    assert "признанная прибыль Эксп1 не выросла" in result.comments[-1]["text"]
    assert "\n\n" in result.comments[-1]["text"]
    opened = result.comments[0]
    assert opened["kind"] == "run_result"
    assert "Признанная прибыль Эксп1" in opened["text"]
    assert "км" not in opened["text"]
    assert "{" not in opened["text"]
    grown = next(item for item in result.comments if item["kind"] == "change_effect" and item["run"] == 2)
    assert grown["improved"] is True
    assert "Результат вырос." in grown["text"]
    flat = next(item for item in result.comments if item["kind"] == "change_effect" and item["run"] == 4)
    assert flat["improved"] is False
    assert flat["streak"] == 2
    edited = next(item for item in result.comments if item["kind"] == "settings_change" and item["applied"])
    assert edited["text"].startswith("Новая правка схемы Эксп1.")
    assert "Снизил желаемую маржу: много отказов из-за высокой ставки." in edited["text"]
    assert "cargo_margin__desired" not in edited["text"]
    assert "{" not in edited["text"]
    ideas = next(item for item in result.comments if item["kind"] == "parameter_proposals")
    assert ideas["applied"] is False
    assert "не применены" in ideas["text"]
    assert "В схему ничего не добавлено." in ideas["text"]
    stored = load_store(result.directory / "settings" / "forwarder_algorithms.json")
    assert stored.default is not None
    assert carrier_revision(stored.default) == default_revision
    assert carrier_revision(stored.companies["Эксп2"]) == other_revision
    assert stored.companies[COMPANY].node("cargo_margin").param("desired") == 12  # type: ignore[union-attr]
    scheme_text = (result.directory / "settings" / "forwarder_algorithms.json").read_text(encoding="utf-8")
    assert "потолок простоя" not in scheme_text
    assert (result.directory / "settings" / "carrier_algorithms.json").read_bytes() == source_carrier
    assert (src / "forwarder_algorithms.json").read_bytes() == source_forwarder
    assert (src / "carrier_algorithms.json").read_bytes() == source_carrier
    note = json.loads((result.directory / "best" / "note.json").read_text(encoding="utf-8"))
    assert note == {"run": 2, "profit_rub": 20, "company_id": COMPANY}
    best = load_store(result.directory / "best" / "forwarder_algorithms.json")
    assert best.companies[COMPANY].node("cargo_margin").param("desired") == 12  # type: ignore[union-attr]
    first = json.loads((result.directory / "archives" / "001" / "manifest.json").read_text(encoding="utf-8"))
    assert first["reason"] == "improve-forwarder"
    assert list(first["companies"]) == [COMPANY]
    assert not (result.directory / "archives" / "001" / "carrier_algorithms.json").exists()
    archived = json.loads(
        (result.directory / "archives" / "001" / "forwarder_algorithms.json").read_text(encoding="utf-8")
    )
    assert "Эксп2" not in archived["companies"]
    later = load_store(result.directory / "archives" / "002" / "forwarder_algorithms.json")
    assert later.companies[COMPANY].node("cargo_margin").param("desired") == 12  # type: ignore[union-attr]
    live = Path(tempfile.gettempdir()) / "tksim-4.sqlite"
    assert all(path.resolve() != live.resolve() for path in result.directory.rglob("*.sqlite"))
    state = json.loads((result.directory / "loop.json").read_text(encoding="utf-8"))
    assert state["company_id"] == COMPANY
    assert state["status"] == "patience"


def test_unchanged_numbers_do_not_create_an_own_scheme(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    _seed(src)
    result = run_loop(
        home,
        src,
        max_runs=2,
        loop_id="loop-same",
        runner=ScriptedRunner([3, 4]),
        client=ScriptedClient([_answer()]),
    )
    assert result.status == "max_runs"
    stored = load_store(result.directory / "settings" / "forwarder_algorithms.json")
    assert COMPANY not in stored.companies
    assert any("остались прежними" in item["text"] for item in result.comments if item["kind"] == "settings_change")


def test_invalid_number_stops_without_a_write(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    _seed(src)
    bad = _answer(**{"cargo_margin__desired": -1})
    result = run_loop(
        home,
        src,
        loop_id="loop-bad",
        runner=ScriptedRunner([5, 5, 5, 5]),
        client=ScriptedClient([bad, bad, bad]),
    )
    assert result.status == "patience"
    assert result.runs == 4
    assert result.streak == 3
    refused = next(item for item in result.comments if str(item.get("reasoning", "")).startswith("неверное значение"))
    assert "{" not in refused["text"]
    assert result.comments[-1]["kind"] == "stop"
    assert "не выросла" in result.comments[-1]["text"]
    stored = load_store(result.directory / "settings" / "forwarder_algorithms.json")
    assert COMPANY not in stored.companies


def test_growth_resets_the_streak(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    _seed(src)
    result = run_loop(
        home,
        src,
        max_runs=3,
        loop_id="loop-grow",
        runner=ScriptedRunner([10, 8, 9]),
        client=ScriptedClient([_answer(cargo_margin__desired=12)] * 3),
    )
    assert result.status == "max_runs"
    assert result.streak == 0
    assert result.best_run == 1


def test_model_refusal_leaves_the_scheme(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    _seed(src)
    client = Boom()
    result = run_loop(home, src, loop_id="loop-key", runner=ScriptedRunner([5, 5, 5, 5]), client=client)
    assert result.status == "patience"
    assert result.runs == 4
    assert result.streak == 3
    assert client.called is True
    refused = [item for item in result.comments if item["kind"] == "settings_change"]
    assert len(refused) == 3
    assert "не менялись" in refused[0]["text"]
    assert "не выросла" in result.comments[-1]["text"]
    stored = load_store(result.directory / "settings" / "forwarder_algorithms.json")
    assert COMPANY not in stored.companies


def test_prompt_and_archive_keep_only_what_exp1_saw(tmp_path: Path) -> None:
    hidden = "C-HIDDEN"
    seen = "C-SEEN"
    actions = _company_actions(
        _view_sim(seen, hidden),
        {"profit_rub": 10, "revenue_rub": 40, "cost_rub": 30},
        COMPANY,
        kind="forwarder",
    )
    blob = json.dumps(actions, ensure_ascii=False)
    assert seen in blob
    assert hidden not in blob
    assert "Эксп2" not in blob
    assert "чужой журнал" not in blob
    assert "loaded_km" not in actions
    assert "empty_km" not in actions
    assert actions["deals"] == 1
    assert "ТК1" in blob
    company = load_scenario().find_company(COMPANY)
    from tksim.improve.forwarder_prompt import build_improve_prompt

    prompt = build_improve_prompt(
        company,
        actions=actions,
        history=[],
        sim_start=load_scenario().clock_start,
        sim_end=load_scenario().clock_start,
    )
    assert hidden not in prompt
    assert "Эксп2" not in prompt
    assert "ТК2" not in prompt
    assert "ТК3" not in prompt
    assert "cost_rub_per_km" not in prompt
    assert "empty_cost_rub_per_km" not in prompt
    assert "75" not in prompt
    assert "₽/км не выдумываются" in prompt
    assert "Общей доски нет" in prompt
    assert "признанную прибыль" in prompt

    start = load_scenario().clock_start
    db = tmp_path / "work.sqlite"
    store = Store(db)
    store.create_run(run_id="run-view", seed=4, scenario_hash="abc", sim_start=start, accel=3600, bus_mode="local")
    store.append_event("run-view", 1, start, "note", {"company_id": "ТК2", "truck_id": "ТК2-1"}, {"cargo_id": hidden})
    store.append_event("run-view", 2, start, "note", {"company_id": COMPANY, "cargo_id": seen, "truck_id": "ТК1-2"}, {})
    store.conn.commit()
    settings = tmp_path / "settings"
    settings.mkdir()
    (settings / "company_settings.json").write_text(
        json.dumps({COMPANY: {"home": "Москва"}, "Эксп2": {"home": "Ярославль"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (settings / "carrier_algorithms.json").write_text(
        json.dumps({"default": None, "companies": {"ТК1": {"id": "tk1"}}}),
        encoding="utf-8",
    )
    (settings / "forwarder_algorithms.json").write_text(
        json.dumps({"default": None, "companies": {COMPANY: {"id": "exp1"}, "Эксп2": {"id": "exp2"}}}),
        encoding="utf-8",
    )
    dest = tmp_path / "saved"
    save_archive(
        dest,
        archive_id="saved-view",
        reason="improve-forwarder",
        seed=4,
        sim_start=start,
        sim_end=start + timedelta(days=30),
        scenario_hash="abc",
        rates_label="тест",
        store=store,
        settings_dir=settings,
        companies={
            COMPANY: {"revenue_rub": 1, "cost_rub": 1, "profit_rub": 0},
            "Эксп2": {"revenue_rub": 9, "cost_rub": 9, "profit_rub": 0},
        },
    )
    store.close()
    restrict_to_company(
        dest,
        COMPANY,
        other_companies=("ТК1", "ТК2", "Эксп2"),
        visible_cargo_ids=(seen,),
        visible_truck_ids=("ТК1-2",),
        side="forwarder",
    )
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert list(manifest["companies"]) == [COMPANY]
    assert "carrier_algorithms.json" not in manifest["settings"]
    assert not (dest / "carrier_algorithms.json").exists()
    companies = json.loads((dest / "company_settings.json").read_text(encoding="utf-8"))
    assert list(companies) == [COMPANY]
    schemes = json.loads((dest / "forwarder_algorithms.json").read_text(encoding="utf-8"))
    assert list(schemes["companies"]) == [COMPANY]
    with sqlite3.connect(dest / "log.sqlite") as conn:
        rows = conn.execute("SELECT refs_json, payload_json FROM event").fetchall()
    dumped = json.dumps(rows, ensure_ascii=False)
    assert hidden not in dumped
    assert seen in dumped


def test_short_run_uses_max_speed_and_skips_the_daily_agent(tmp_path: Path) -> None:
    src, home = _dirs(tmp_path)
    (src / "system_settings.json").write_text(
        json.dumps({"speed": {"default_local": 60}}, ensure_ascii=False),
        encoding="utf-8",
    )
    original = (src / "system_settings.json").read_bytes()
    start = load_scenario().clock_start
    client = Boom()
    result = run_loop(
        home,
        src,
        seed=4,
        horizon=start + timedelta(minutes=30),
        max_runs=1,
        loop_id="loop-short",
        runner=MonthRunner(GapRateProvider()),
        client=client,
    )
    assert result.status == "max_runs"
    assert result.runs == 1
    assert client.called is False
    manifest = json.loads((result.directory / "archives" / "001" / "manifest.json").read_text(encoding="utf-8"))
    assert list(manifest["companies"]) == [COMPANY]
    assert datetime.fromisoformat(manifest["sim_end"]) == start + timedelta(minutes=30)
    with sqlite3.connect(result.directory / "archives" / "001" / "log.sqlite") as conn:
        kinds = [row[0] for row in conn.execute("SELECT type FROM event")]
        accel = conn.execute("SELECT accel FROM run").fetchone()
    assert "daily_parameters" not in kinds
    assert accel is not None and accel[0] == 3600
    assert (src / "system_settings.json").read_bytes() == original
    saved = json.loads((result.directory / "settings" / "system_settings.json").read_text(encoding="utf-8"))
    assert saved["speed"]["default_local"] == 60


def test_failed_filter_removes_the_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, home = _dirs(tmp_path)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("фильтр")

    monkeypatch.setattr("tksim.improve.forwarder_loop.restrict_to_company", boom)
    with pytest.raises(sqlite3.OperationalError):
        run_loop(home, src, max_runs=1, loop_id="loop-filter", runner=ScriptedRunner([1]), client=Boom())
    assert not (home / "loop-filter" / "archives" / "001").exists()


def test_cli_rejects_a_bad_patience_before_the_loop(tmp_path: Path) -> None:
    runner = ScriptedRunner([1])
    code = run_cli(["--patience", "0", "--home", str(tmp_path / "home"), "--settings", str(tmp_path)], runner=runner)
    assert code == 1
    assert runner.seeds == []


class ScriptedRunner:
    def __init__(self, profits: list[int]) -> None:
        self.profits = list(profits)
        self.seeds: list[int] = []
        self.desired: list[float] = []

    def run(self, request: RunRequest) -> tuple[RunResult, Store]:
        self.seeds.append(request.seed)
        assert request.company_id == COMPANY
        scenario = scenario_with_settings(request.settings_dir)
        self.desired.append(values_map(scenario.find_company(COMPANY))["cargo_margin__desired"])
        profit = self.profits.pop(0)
        request.log_path.parent.mkdir(parents=True, exist_ok=True)
        store = Store(request.log_path)
        store.create_run(
            run_id=request.run_id,
            seed=request.seed,
            scenario_hash=scenario.scenario_hash,
            sim_start=scenario.clock_start,
            accel=3600,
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
                actions={"profit_rub": profit, "deals": 2, "offer_states": {"declined": 1}, "messages": []},
                other_companies=tuple(
                    company.company_id for company in scenario.companies if company.company_id != COMPANY
                ),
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
        if name == "exp1_parameter_ideas":
            return json.dumps(
                {
                    "proposals": [{"name": "потолок простоя", "why": "реже ждать ответа"}],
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
    company = load_scenario().find_company(COMPANY)
    payload: dict[str, Any] = {}
    for key, value in values_map(company).items():
        number = overrides.get(key, value)
        payload[key] = int(number) if float(number) == int(number) and key.endswith(("hours", "collect", "wait", "after")) else number
    payload["reasoning"] = json.dumps(
        {"reasoning": "Снизил желаемую маржу: много отказов из-за высокой ставки.", "desired": 12},
        ensure_ascii=False,
    )
    return json.dumps(payload)


def _view_sim(seen: str, hidden: str) -> Any:
    cargos = {
        seen: SimpleNamespace(cargo_id=seen, visibility=(COMPANY, "ТК1"), origin="msk", dest="kzn"),
        hidden: SimpleNamespace(cargo_id=hidden, visibility=("ТК2",), origin="vrn", dest="kzn"),
    }
    offers = {
        "o1": SimpleNamespace(
            offer_id="o1",
            carrier_id="ТК1",
            cargo_id=seen,
            state="quoted",
            reason=None,
            rate_rub=100,
            counter_rate_rub=None,
            forwarder_id=COMPANY,
            truck_id="ТК1-2",
        ),
        "o-hidden": SimpleNamespace(
            offer_id="o-hidden",
            carrier_id="ТК1",
            cargo_id=hidden,
            state="declined",
            reason="low_rate",
            rate_rub=1,
            counter_rate_rub=None,
            forwarder_id=COMPANY,
            truck_id=None,
        ),
        "o-other": SimpleNamespace(
            offer_id="o-other",
            carrier_id="ТК2",
            cargo_id=seen,
            state="declined",
            reason="low_rate",
            rate_rub=9,
            counter_rate_rub=None,
            forwarder_id="Эксп2",
            truck_id=None,
        ),
    }
    messages = {
        "d1": [SimpleNamespace(sender=COMPANY, text="Ставка 100 ₽.", sim_at=None)],
        "d2": [SimpleNamespace(sender="Эксп2", text="чужой журнал", sim_at=None)],
    }
    bus = SimpleNamespace(
        conversations={
            "d1": SimpleNamespace(conversation_id="d1", cargo_id=seen, forwarder_id=COMPANY, carrier_id="ТК1"),
            "d2": SimpleNamespace(conversation_id="d2", cargo_id=hidden, forwarder_id="Эксп2", carrier_id="ТК2"),
        },
        messages_in=lambda cid: messages.get(cid, []),
    )
    engine = SimpleNamespace(
        scenario=SimpleNamespace(city=lambda code: SimpleNamespace(name=code)),
        clock=SimpleNamespace(now=START),
        trucks={},
        retired_trucks={},
    )
    return SimpleNamespace(
        offers=offers,
        cargos=cargos,
        deals={
            "d": SimpleNamespace(
                carrier_id="ТК1", customer_id=COMPANY, cargo_id=seen, pair_cargo_id=None, truck_id="ТК1-2"
            ),
            "e": SimpleNamespace(
                carrier_id="ТК2", customer_id="Эксп2", cargo_id=hidden, pair_cargo_id=None, truck_id="ТК2-1"
            ),
        },
        bus=bus,
        engine=engine,
        plans={},
    )


def _seed(src: Path) -> None:
    write_store(src / "forwarder_algorithms.json", ForwarderStore(default=DEFAULT_ALGORITHM, companies={"Эксп2": DEFAULT_ALGORITHM}))
    write_carrier(src / "carrier_algorithms.json", AlgorithmStore(default=CARRIER_DEFAULT, companies={}))
    (src / "company_settings.json").write_text("{}\n", encoding="utf-8")


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "settings"
    home = tmp_path / "home"
    src.mkdir()
    home.mkdir()
    return src, home
