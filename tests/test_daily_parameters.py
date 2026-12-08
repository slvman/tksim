"""Дневной агент ТК1: пауза в 18:00, числа схемы с утра, журнал, чужие данные не уходят."""

from __future__ import annotations

import io
import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime
from email.message import Message
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import LOGIC_ALGORITHM
from test_phase1_sim import _cargo
from tksim.agents.daily import (
    _OMITTED_REQUEST_KEYS,
    API_KEY_ENV,
    API_URL,
    DAILY_COMPANY,
    DEFAULT_EVERY_N_DAYS,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_INHERITED,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    DEFAULT_RETRIES,
    DEFAULT_TEMPERATURE,
    DEFAULT_TIMEOUT_S,
    HISTORY_HINT,
    ISOLATION,
    SYSTEM_PROMPT,
    DailyAgentError,
    DailyCallConfig,
    DailyParameterAgent,
    OpenAIParameterClient,
    apply_tuning,
    build_prompt,
    company_view,
    day_facts,
    parameter_chart,
    parse_patch,
)
from tksim.algorithm import DEFAULT_ALGORITHM, scheme_numbers
from tksim.rates.provider import GapRateProvider
from tksim.scenario import CarrierTuning, Scenario, with_company_tuning
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.sim.types import Offer
from tksim.web.app import create_app
from tksim.web.company import build_company
from tksim.web.company_settings import apply_company_patch, patch_from_company
from tksim.web.session import LiveSession
from tksim.web.settings import SystemSettings, apply_system_settings
from tksim.world.clock import MSK
from tksim.world.engine import WorldEngine

CLOSE = datetime(2026, 11, 2, 18, 0, tzinfo=MSK)
NEXT_CLOSE = datetime(2026, 11, 3, 18, 0, tzinfo=MSK)
MORNING = datetime(2026, 11, 3, 8, 0, tzinfo=MSK)
SECOND = datetime(2026, 11, 4, 8, 0, tzinfo=MSK)
THIRD_MORNING = datetime(2026, 11, 5, 8, 0, tzinfo=MSK)
FOURTH_CLOSE = datetime(2026, 11, 4, 18, 0, tzinfo=MSK)
SECRET = "СЕКРЕТ-ТК2-ЖУРНАЛ-77"
OWN_TEXT = "своя ставка 1000"


# Числа встроенной схемы: двадцать два параметра ТК и девять чисел блоков.
SCHEME_KEYS = [
    "home_direction_margin",
    "out_direction_margin",
    "pass_direction_margin",
    "idle_margin_discount",
    "idle_step_hours",
    "idle_discount_cap",
    "chain_surcharge",
    "chain_surcharge_cap",
    "margin_min",
    "margin_max",
    "concession_step",
    "round_trip_margin_pct",
    "route_day_min",
    "route_day_wait_hours",
    "route_day_tie_rub",
    "position_value_share_pct",
    "wait_day_cost",
    "rival_edge_rub",
    "reply_reserve_min",
    "return_ask_limit",
    "search_empty_km",
    "deal_pace_days",
    "instant__extra",
    "wait__min",
    "wait__max",
    "stall__limit",
    "idle_seek__limit",
    "idle_seek__pause",
    "idle_seek__ahead",
    "idle_seek__over",
    "idle_seek__step",
]


def _json(**overrides: object) -> str:
    """Ответ модели: все числа схемы ТК в условной экономике, пять чисел порога сдвинуты."""
    body: dict[str, object] = {
        number.key: number.value for number in scheme_numbers(LOGIC_ALGORITHM, DEFAULT_INHERITED)
    }
    assert list(body) == SCHEME_KEYS
    body.update(
        home_direction_margin=6,
        idle_margin_discount=2,
        chain_surcharge=1,
        round_trip_margin_pct=8,
        concession_step=1.5,
        reasoning="Поднимаю маржу домой, потому что порожний пробег съел день.",
    )
    body.update(overrides)
    return json.dumps(body)


class Script:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []
        self.seen: list[tuple[datetime, CarrierTuning]] = []
        self.sim: WorldSim | None = None

    def complete(self, prompt: str) -> str:
        assert self.sim is not None
        self.prompts.append(prompt)
        self.seen.append((self.sim.engine.clock.now, self.sim._company(DAILY_COMPANY).tuning))
        if not self.responses:
            return ""
        return self.responses.pop(0)


class Sleeper:
    def complete(self, prompt: str) -> str:
        time.sleep(30)
        return _json()


class Boom:
    def complete(self, prompt: str) -> str:
        raise DailyAgentError("ошибка API (401)")


def _world(
    scenario: Scenario,
    tmp_path: Path,
    client: Script | Sleeper | Boom,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    every_n_days: int = DEFAULT_EVERY_N_DAYS,
) -> tuple[WorldEngine, WorldSim]:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "day.sqlite", run_id="day")
    sim = WorldSim(
        engine,
        GapRateProvider(),
        seed=4,
        daily_agent=DailyParameterAgent(client, timeout_s=timeout_s, every_n_days=every_n_days),
    )
    # Эти тесты проверяют сам вызов. В прогоне без настройки модель выключена.
    sim.daily_enabled = True
    if isinstance(client, Script):
        client.sim = sim
    return engine, sim


def test_parse_requires_exactly_the_scheme_numbers_and_reasoning(scenario: Scenario) -> None:
    company = scenario.find_company("ТК1")
    parsed = parse_patch(_json(), company)
    assert not isinstance(parsed, str)
    assert list(parsed.values) == SCHEME_KEYS
    assert parsed.values["home_direction_margin"] == 6
    assert parsed.algorithm.params.home_direction_margin == 6
    assert parsed.algorithm.params.concession_step == 1.5
    # Блоки и связи те же, что были: изменились только числа.
    assert parsed.algorithm.edges == DEFAULT_ALGORITHM.edges
    assert [node.node_id for node in parsed.algorithm.nodes] == [node.node_id for node in DEFAULT_ALGORITHM.nodes]
    assert parse_patch("", company) == "пустой ответ"
    assert parse_patch("   ", company) == "пустой ответ"
    assert parse_patch("не json", company) == "неверная форма ответа"
    assert parse_patch(_json(reasoning="  "), company) == "неверная форма ответа"
    extra = json.loads(_json())
    extra["note"] = 1
    assert parse_patch(json.dumps(extra), company) == "неверная форма ответа"
    for key in ("chain_surcharge", "margin_max", "instant__extra", "stall__limit"):
        missing = json.loads(_json())
        del missing[key]
        assert parse_patch(json.dumps(missing), company) == "неверная форма ответа", key
    flagged = json.loads(_json())
    flagged["home_direction_margin"] = True
    assert parse_patch(json.dumps(flagged), company) == "неверная форма ответа"


def test_parse_refuses_numbers_outside_their_bounds(scenario: Scenario) -> None:
    company = scenario.find_company("ТК1")
    for overrides, text in (
        ({"wait__min": 30}, "«от» больше «до»"),
        ({"wait__max": 12.5}, "нужно целое число"),
        ({"stall__limit": -5}, "нужно целое число ≥ 0"),
        ({"idle_step_hours": 0}, "нужно число больше 0"),
        ({"out_direction_margin": -1}, "нужно число ≥ 0"),
        ({"margin_min": 31}, "«Маржа не ниже» больше"),
    ):
        refused = parse_patch(_json(**overrides), company)
        assert isinstance(refused, str) and refused.startswith("неверное значение: "), overrides
        assert text in refused, refused
    # У пяти чисел порога границ нет, как и раньше.
    free = parse_patch(_json(home_direction_margin=-3, concession_step=-2, round_trip_margin_pct=-1), company)
    assert not isinstance(free, str) and free.values["home_direction_margin"] == -3


def test_eighteen_waits_then_applies_on_the_next_morning(scenario: Scenario, tmp_path: Path) -> None:
    first = json.loads(_json())
    script = Script([_json(), _json(home_direction_margin=7, reasoning="Второй день чуть выше.")])
    engine, sim = _world(scenario, tmp_path, script)
    now = engine.clock.now
    cargo = _cargo(
        now,
        cargo_id="C-KEEP",
        owner_company_id="ТК1",
        visibility=("ТК1",),
    )
    sim.add_cargo(cargo)
    truck = next(item for item in engine.trucks.values() if item.company_id == "ТК1")
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    kept_rate = sim.deals[cargo.cargo_id].carrier_rate_rub
    kept_end = sim.plans[cargo.cargo_id].unload_end
    kept_dead = sim.plans[cargo.cargo_id].deadhead_km
    offer = Offer(
        offer_id="O-OPEN",
        cargo_id=cargo.cargo_id,
        forwarder_id="Эксп1",
        carrier_id="ТК1",
        round=1,
        rate_rub=1,
        state="sent",
    )
    sim.offers[offer.offer_id] = offer
    try:
        sim.run_until(SECOND)
        assert [moment for moment, _tuning in script.seen] == [CLOSE, NEXT_CLOSE]
        assert script.seen[0][1] == CarrierTuning()
        assert script.seen[1][1].home_direction_margin == first["home_direction_margin"]
        assert engine.clock.now == SECOND
        tuning = sim._company("ТК1").tuning
        assert tuning.home_direction_margin == 7
        assert tuning.idle_margin_discount == 2
        assert tuning.chain_surcharge == 1
        assert tuning.round_trip_margin_pct == 8
        assert tuning.concession_step == 1.5
        assert sim._company("ТК2").tuning == CarrierTuning()
        assert sim._company("ТК3").tuning == CarrierTuning()
        assert sim.plans[cargo.cargo_id].unload_end == kept_end
        assert sim.plans[cargo.cargo_id].deadhead_km == kept_dead
        assert sim.deals[cargo.cargo_id].carrier_rate_rub == kept_rate
        assert offer.state == "released"
        assert offer.reason == "day_end"
        assert [row.sim_date for row in sim.parameter_journal] == ["02.11.2026", "03.11.2026"]
        assert all(not row.unchanged for row in sim.parameter_journal)
        assert (
            "4 → 6" in sim.parameter_journal[0].title() or "4 → 6" in sim.parameter_journal[0].detail()["transitions"]
        )
    finally:
        engine.close()


def test_invalid_response_leaves_parameters_and_writes_unchanged(scenario: Scenario, tmp_path: Path) -> None:
    script = Script(["", "не json"])
    engine, sim = _world(scenario, tmp_path, script)
    try:
        sim.run_until(SECOND)
        assert sim._company("ТК1").tuning == CarrierTuning()
        assert [row.reason for row in sim.parameter_journal] == ["пустой ответ", "неверная форма ответа"]
        assert all(row.unchanged and row.before == row.after for row in sim.parameter_journal)
        assert all(list(row.before) == SCHEME_KEYS for row in sim.parameter_journal)
        assert sim.parameter_journal[0].before["home_direction_margin"] == 4
        assert all("без изменений" in row.title() for row in sim.parameter_journal)
        assert all(row.company_id == "ТК1" for row in sim.parameter_journal)
    finally:
        engine.close()


def test_api_error_is_an_unchanged_row(scenario: Scenario, tmp_path: Path) -> None:
    engine, sim = _world(scenario, tmp_path, Boom())
    try:
        pending = sim.daily_agent.propose(sim, engine.clock.now) if sim.daily_agent is not None else "skip"
        assert pending is None
        assert sim._company("ТК1").tuning == CarrierTuning()
        assert sim.parameter_journal[0].unchanged
        assert sim.parameter_journal[0].reason == "ошибка API (401)"
        assert "без изменений" in sim.parameter_journal[0].title()
    finally:
        engine.close()


def test_timeout_does_not_hold_the_day(scenario: Scenario, tmp_path: Path) -> None:
    engine, sim = _world(scenario, tmp_path, Sleeper(), timeout_s=0.2)
    started = time.monotonic()
    try:
        sim.run_until(MORNING)
        assert time.monotonic() - started < 20
        assert engine.clock.now == MORNING
        assert sim._company("ТК1").tuning == CarrierTuning()
        assert sim.parameter_journal[-1].unchanged
        assert sim.parameter_journal[-1].reason == "таймаут"
    finally:
        engine.close()


def test_only_tk1_is_retuned_and_the_prompt_has_no_foreign_fields(scenario: Scenario, tmp_path: Path) -> None:
    script = Script([_json()])
    engine, sim = _world(scenario, tmp_path, script)
    engine.scenario = replace(
        engine.scenario,
        companies=tuple(
            replace(company, cost_rub_per_km=654321.0) if company.company_id == "ТК2" else company
            for company in engine.scenario.companies
        ),
    )
    engine.scenario = with_company_tuning(
        engine.scenario,
        "ТК2",
        CarrierTuning(home_direction_margin=19.75, concession_step=19.75),
    )
    sim.generator.scenario = engine.scenario
    secret = sim.bus.start(forwarder_id="Эксп2", carrier_id="ТК2", cargo_id="C-SECRET", title="чужой")
    assert secret is not None
    sim.bus.send(
        conversation_id=secret.conversation_id,
        sender="Эксп2",
        recipient="ТК2",
        text=SECRET,
        envelope=None,
    )
    own = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-OWN", title="свой")
    assert own is not None
    sim.bus.send(
        conversation_id=own.conversation_id,
        sender="Эксп1",
        recipient="ТК1",
        text=OWN_TEXT,
        envelope=None,
    )
    view = company_view(sim, engine.clock.now)
    dumped = json.dumps(view, ensure_ascii=False)
    assert set(view) == {
        "company_id",
        "sim_date",
        "objective",
        "isolation",
        "history",
        "decisions",
        "parameters",
        "money",
        "fleet",
        "idle_hours_total",
        "empty_km",
        "deals",
        "dialogs",
        "detail_window_start",
        "omitted",
    }
    assert view["history"]
    day_keys = {
        "sim_date",
        "profit_rub",
        "revenue_rub",
        "loaded_km",
        "empty_km",
        "idle_hours",
        "deals",
        "parameters",
    }
    assert all(set(day) == day_keys for day in view["history"])
    dumped_history = json.dumps({"history": view["history"], "decisions": view["decisions"]}, ensure_ascii=False)
    assert view["company_id"] == "ТК1"
    assert view["isolation"] == ISOLATION
    assert SECRET not in dumped
    assert "654321" not in dumped
    assert "19.75" not in dumped
    assert "ТК2" not in dumped
    assert "ТК3" not in dumped
    assert OWN_TEXT in dumped
    prompt = build_prompt(sim, engine.clock.now)
    assert ISOLATION in prompt
    assert HISTORY_HINT in prompt
    assert SECRET not in dumped_history
    assert "654321" not in dumped_history
    assert "19.75" not in dumped_history
    assert "ТК2" not in dumped_history
    assert SECRET not in prompt
    assert "654321" not in prompt
    assert "19.75" not in prompt
    assert "ТК2" not in prompt
    try:
        sim.run_until(MORNING)
        assert len(script.prompts) == 1
        sent = script.prompts[0]
        assert ISOLATION in sent
        assert HISTORY_HINT in sent
        assert '"history"' in sent
        assert '"decisions"' in sent
        assert SECRET not in sent
        assert "654321" not in sent
        assert "19.75" not in sent
        assert "ТК2" not in sent
        assert "ТК3" not in sent
        assert OWN_TEXT in sent
        assert sim._company("ТК1").tuning.home_direction_margin == 6
        assert sim._company("ТК2").tuning.home_direction_margin == 19.75
        assert sim._company("ТК2").cost_rub_per_km == 654321.0
        assert sim._company("ТК3").tuning == CarrierTuning()
        page = build_company(sim, "ТК1")
        assert page is not None and page["daily_agent"] is True
        row = page["parameter_journal"][0]
        assert row["sim_date"] == "02.11.2026"
        assert row["unchanged"] is False
        assert [change["key"] for change in row["changes"]] == SCHEME_KEYS
        assert [change["label"] for change in row["changes"]] == [
            "маржа направления домой",
            "маржа выезда из дома",
            "маржа плеча мимо дома",
            "скидка маржи за простой",
            "шаг простоя, ч",
            "потолок скидки за простой",
            "надбавка за цепочку не домой",
            "потолок надбавки за цепочку",
            "маржа не ниже",
            "маржа не выше",
            "шаг уступки",
            "порог пары «в круг», %",
            "норма круга на машино-день, ₽",
            "срок снижения нормы круга за простой, ч",
            "допуск сравнения кругов, ₽",
            "учёт ценности города выгрузки, %",
            "стоимость суток ожидания груза, ₽",
            "порог ждать другой диалог, ₽",
            "запас до конца дня, мин",
            "вопросов об обратном грузе, шт.",
            "предел порожнего подгона своего поиска, км",
            "окно темпа своих сделок, сут.",
            "«Покрывает маржу + запас?»: запас к марже",
            "«Ожидание»: окно от, мин",
            "«Ожидание»: окно до, мин",
            "«Ожидание»: пауза не дольше, мин",
            "«Искать продолжение»: вопросов за поиск, шт.",
            "«Искать продолжение»: пауза между поисками, мин",
            "«Искать продолжение»: начинать до конца рейса, ч",
            "«Искать продолжение»: ставка не дороже средней ATI на, %",
            "«Искать продолжение»: повторять при снижении ставки на, %",
        ]
        home = next(change for change in row["changes"] if change["key"] == "home_direction_margin")
        assert home["before"] == 4
        assert home["after"] == 6
        assert "порожний" in row["reasoning"]
        other = build_company(sim, "ТК2")
        assert other is not None and other["daily_agent"] is False and other["parameter_journal"] == []
        engine.flush()
        stored = [event for event in engine.store.events(engine.run_id) if event.type == "daily_parameters"]
        assert stored and stored[0].payload["company_id"] == "ТК1"
        assert "654321" not in json.dumps(stored[0].payload, ensure_ascii=False)
    finally:
        engine.close()


def test_journal_row_reaches_the_company_page(tmp_path: Path) -> None:
    script = Script(["{}"])
    session = LiveSession(tmp_path / "live.sqlite", seed=4)
    assert session.sim.daily_agent is not None
    session.set_model(True)
    session.sim.daily_agent = DailyParameterAgent(script)
    script.sim = session.sim
    try:
        session.sim.run_until(MORNING)
        session._capture()
        rows = [item for item in session.journal if item["type"] == "parameters"]
        assert len(rows) == 1
        assert rows[0]["companies"] == ["ТК1"]
        assert "без изменений" in rows[0]["title"]
        assert rows[0]["detail"]["reason"] == "неверная форма ответа"
        page = session.company("ТК1")
        assert page is not None
        assert page["parameter_journal"][0]["unchanged"] is True
        assert page["parameter_journal"][0]["sim_date"] == "02.11.2026"
        absent = session.company("ТК2")
        assert absent is not None and absent["parameter_journal"] == []
    finally:
        session.close()


def test_concession_step_lowers_only_the_negotiated_rate(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=1)
    now = engine.clock.now
    cargo = _cargo(now, cargo_id="C-CONC")
    sim.add_cargo(cargo)
    base = sim._min_rate("ТК1", cargo)
    assert base is not None and base > 0
    apply_tuning(sim, "ТК1", CarrierTuning(concession_step=5))
    lowered = sim._min_rate("ТК1", cargo)
    assert lowered is not None and lowered < base
    cargo.price_rub = float(lowered)
    assert sim._best_plan("ТК1", cargo, external=False) is None
    reason, plan = sim._decide("ТК1", cargo, float(lowered))
    assert reason is None and plan is not None
    assert sim._decide("ТК1", cargo, float(lowered - 1)) == ("low_rate", None)


def test_company_and_system_patches_keep_tuning(scenario: Scenario) -> None:
    tuned = with_company_tuning(scenario, "ТК1", CarrierTuning(home_direction_margin=9, concession_step=2))
    patched = apply_company_patch(tuned, "ТК1", patch_from_company(tuned, "ТК1"))
    assert patched.find_company("ТК1").tuning.home_direction_margin == 9
    assert patched.find_company("ТК2").tuning == CarrierTuning()
    again = apply_system_settings(tuned, SystemSettings.from_scenario(tuned))
    assert again.find_company("ТК1").tuning.concession_step == 2


def test_model_page_stores_the_model_name_and_shows_the_journal(tmp_path: Path) -> None:
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "ui.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        page = client.get("/model")
        assert page.status_code == 200
        assert 'data-key="agent.model"' in page.text
        assert 'data-key="agent.temperature"' in page.text
        assert 'data-key="agent.timeout_s"' in page.text
        assert 'data-key="agent.max_tokens"' in page.text
        assert 'data-key="agent.retries"' in page.text
        assert 'data-key="agent.history_days"' in page.text
        assert 'data-key="agent.every_n_days"' in page.text
        assert "Раз в сколько дней править параметры" in page.text
        assert "OPENAI_API_KEY" in page.text
        assert 'id="parameter-journal"' in page.text
        assert 'id="parameter-chart"' in page.text
        assert 'id="daily-call"' in page.text
        assert "Решения по дням" in page.text
        assert "Модель анализирует день" in page.text
        settings_page = client.get("/settings").text
        assert 'data-key="agent.' not in settings_page
        assert 'href="/model"' in settings_page
        company = client.get("/company/ТК1").text
        assert 'id="parameter-journal"' not in company
        assert 'href="/model"' in company
        assert 'id="daily-call"' in company
        model = client.get("/api/model").json()
        assert model["company_id"] == "ТК1"
        assert model["parameter_journal"] == []
        assert model["parameter_chart"]["dates"] == []
        assert model["daily_call"] is None
        defaults = {
            "model": DEFAULT_MODEL,
            "temperature": DEFAULT_TEMPERATURE,
            "timeout_s": DEFAULT_TIMEOUT_S,
            "max_tokens": DEFAULT_MAX_TOKENS,
            "retries": DEFAULT_RETRIES,
            "history_days": DEFAULT_HISTORY_DAYS,
            "every_n_days": DEFAULT_EVERY_N_DAYS,
        }
        assert client.get("/api/model/settings").json() == {"agent": defaults}
        assert client.get("/api/model/settings/defaults").json() == {"agent": defaults}
        body = client.get("/api/settings").json()
        assert body["agent"] == defaults
        tuned = {"agent": {**defaults, "model": "gpt-test-model"}}
        saved = client.post("/api/model/settings", json=tuned)
        assert saved.status_code == 200
        assert saved.json() == tuned
        assert client.app.state.session.system.daily_agent_model == "gpt-test-model"
        assert json.loads(path.read_text(encoding="utf-8"))["agent"]["model"] == "gpt-test-model"
        assert client.post("/api/model/settings", json={"day": {}}).status_code == 422
        # Общие настройки без раздела agent не сбрасывают модель к сценарию.
        bare = json.loads(json.dumps(body))
        del bare["agent"]
        kept = client.post("/api/settings", json=bare)
        assert kept.status_code == 200
        assert kept.json()["agent"]["model"] == "gpt-test-model"
        blank = {"agent": {**defaults, "model": " "}}
        assert client.post("/api/model/settings", json=blank).status_code == 422
        assert client.app.state.session.system.daily_agent_model == "gpt-test-model"
        script = client.get("/static/model.js").text
        assert "parameter_journal" in script
        assert "parameter_chart" in script
        assert "без изменений" in script
        assert "применено" in script
        assert "ошибка API" in script
        assert "Видела:" in script
        assert "→" in script
        assert 'preserveAspectRatio", "none"' in script
        assert 'vector-effect", "non-scaling-stroke"' in script
        assert "seenText(row.seen)" in script
        assert "row.changes" in script
        assert "/api/model/settings" in script
        css = client.get("/static/model.css").text
        assert "#parameter-journal" in css and "min-height: 180px" in css
        body["agent"]["model"] = "gpt-test-model"
        assert 'id="daily-call"' in client.get("/").text
        dashboard = client.get("/static/app.js").text
        assert "daily_call" in dashboard
        assert "Модель анализирует день" in dashboard
        body["agent"]["retries"] = 2
        assert client.post("/api/settings", json=body).status_code == 422
        body["agent"]["retries"] = DEFAULT_RETRIES
        body["agent"]["every_n_days"] = 0
        assert client.post("/api/settings", json=body).status_code == 422
        body["agent"]["every_n_days"] = -1
        assert client.post("/api/settings", json=body).status_code == 422
        assert client.app.state.session.system.daily_agent_every_n_days == DEFAULT_EVERY_N_DAYS
        body["agent"]["every_n_days"] = 3
        ok = client.post("/api/settings", json=body)
        assert ok.status_code == 200
        assert ok.json()["agent"]["every_n_days"] == 3
        assert client.app.state.session.system.daily_agent_every_n_days == 3
        assert client.app.state.session.sim.daily_agent.every_n_days == 3


def _openai_message(content: str) -> str:
    return json.dumps({"choices": [{"message": {"content": content}}]})


class _HTTP:
    def __init__(self, text: str) -> None:
        self._raw = text.encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _HTTP:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(API_URL, code, "err", Message(), io.BytesIO(b""))


def test_openai_client_sends_locked_call_settings_and_does_not_retry_bad_json(
    monkeypatch: pytest.MonkeyPatch,
    scenario: Scenario,
) -> None:
    calls: list[tuple[dict[str, object], float]] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float = 0, **_kwargs: object) -> _HTTP:
        assert request.data is not None
        body = json.loads(request.data.decode("utf-8"))
        calls.append((body, timeout))
        return _HTTP(_openai_message("не json"))

    monkeypatch.setenv(API_KEY_ENV, "sk-test")
    monkeypatch.setattr("tksim.agents.daily.urllib.request.urlopen", fake_urlopen)
    client = OpenAIParameterClient(config=DailyCallConfig())
    assert client.config() == DailyCallConfig(
        model=DEFAULT_MODEL,
        temperature=DEFAULT_TEMPERATURE,
        timeout_s=DEFAULT_TIMEOUT_S,
        max_tokens=DEFAULT_MAX_TOKENS,
        retries=DEFAULT_RETRIES,
        history_days=DEFAULT_HISTORY_DAYS,
    )
    text = client.complete("промпт")
    assert text == "не json"
    assert len(calls) == 1
    body, timeout = calls[0]
    assert timeout == DEFAULT_TIMEOUT_S
    assert body["model"] == DEFAULT_MODEL
    assert body["temperature"] == DEFAULT_TEMPERATURE
    assert body["max_tokens"] == DEFAULT_MAX_TOKENS
    assert body["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert body["messages"][1]["content"] == "промпт"
    schema = body["response_format"]
    assert schema["type"] == "json_schema"
    assert schema["json_schema"]["strict"] is True
    assert schema["json_schema"]["schema"]["required"] == [*SCHEME_KEYS, "reasoning"]
    properties = schema["json_schema"]["schema"]["properties"]
    assert properties["home_direction_margin"]["type"] == "number"
    assert properties["wait__min"] == {"type": "integer", "description": "«Ожидание»: окно от, мин"}
    for key in _OMITTED_REQUEST_KEYS:
        assert key not in body
    # Агент шлёт схему ответа под числа своей компании: клиент отправляет её как есть.
    own = {"type": "json_schema", "json_schema": {"name": "x", "strict": True, "schema": {"type": "object"}}}
    client.complete("промпт", own)
    assert calls[1][0]["response_format"] == own
    parsed = parse_patch(text, scenario.find_company("ТК1"))
    assert parsed == "неверная форма ответа"


def test_openai_client_expands_the_response_budget_for_large_schemes(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    def respond(request, **kwargs):
        sent.append(json.loads(request.data))
        return _HTTP(_openai_message("{}"))

    monkeypatch.setenv(API_KEY_ENV, "sk-test")
    monkeypatch.setattr("tksim.agents.daily.urllib.request.urlopen", respond)
    client = OpenAIParameterClient(config=DailyCallConfig())
    client.complete("small")
    schema = sent[0]["response_format"]
    required = schema["json_schema"]["schema"]["required"]
    properties = schema["json_schema"]["schema"]["properties"]
    for index in range(90):
        key = f"{index:040d}__extra"
        required.append(key)
        properties[key] = {"type": "number"}
    client.complete("large", schema)
    assert sent[0]["max_tokens"] == DEFAULT_MAX_TOKENS
    assert sent[1]["max_tokens"] >= DEFAULT_MAX_TOKENS + 90 * 40
    assert sent[1]["response_format"] == schema


def test_openai_client_retries_once_on_429_not_on_400(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float = 0, **_kwargs: object) -> _HTTP:
        del request, timeout
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise _http_error(429)
        return _HTTP(_openai_message(_json()))

    monkeypatch.setenv(API_KEY_ENV, "sk-test")
    monkeypatch.setattr("tksim.agents.daily.urllib.request.urlopen", fake_urlopen)
    client = OpenAIParameterClient(config=DailyCallConfig())
    assert json.loads(client.complete("п"))["home_direction_margin"] == 6
    assert calls == [1, 2]

    calls.clear()

    def once(request: urllib.request.Request, timeout: float = 0, **_kwargs: object) -> _HTTP:
        del request, timeout
        calls.append(1)
        raise _http_error(400)

    monkeypatch.setattr("tksim.agents.daily.urllib.request.urlopen", once)
    try:
        client.complete("п")
    except DailyAgentError as exc:
        assert "400" in str(exc)
    else:
        raise AssertionError("400 must fail")
    assert calls == [1]


def test_live_session_wires_call_settings_into_the_client(tmp_path: Path) -> None:
    session = LiveSession(tmp_path / "live.sqlite", seed=4)
    try:
        assert session.sim.daily_agent is not None
        client = session.sim.daily_agent._client
        assert isinstance(client, OpenAIParameterClient)
        assert client.config() == session.system.daily_call() == DailyCallConfig()
        assert session.sim.daily_agent.timeout_s == DailyCallConfig().wait_s()
        assert session.sim.daily_agent.history_days == DEFAULT_HISTORY_DAYS
        assert session.sim.daily_agent.every_n_days == DEFAULT_EVERY_N_DAYS
    finally:
        session.close()


def test_default_every_n_days_matches_daily_cadence(scenario: Scenario, tmp_path: Path) -> None:
    script = Script([_json(reasoning="День один."), _json(home_direction_margin=7, reasoning="День два.")])
    engine, sim = _world(scenario, tmp_path, script)
    assert sim.daily_agent is not None
    assert sim.daily_agent.every_n_days == 1
    try:
        sim.run_until(SECOND)
        assert [moment for moment, _tuning in script.seen] == [CLOSE, NEXT_CLOSE]
        assert [row.sim_date for row in sim.parameter_journal] == ["02.11.2026", "03.11.2026"]
    finally:
        engine.close()


def test_every_n_days_two_skips_the_intermediate_evening(scenario: Scenario, tmp_path: Path) -> None:
    script = Script(
        [
            _json(reasoning="Первый вечер."),
            _json(home_direction_margin=7, reasoning="Третий вечер."),
        ]
    )
    engine, sim = _world(scenario, tmp_path, script, every_n_days=2)
    try:
        sim.run_until(THIRD_MORNING)
        assert [moment for moment, _tuning in script.seen] == [CLOSE, FOURTH_CLOSE]
        assert [row.sim_date for row in sim.parameter_journal] == ["02.11.2026", "04.11.2026"]
        assert sim._company("ТК1").tuning.home_direction_margin == 7
        assert engine.clock.now == THIRD_MORNING
    finally:
        engine.close()


def test_non_positive_every_n_days_is_not_stored(tmp_path: Path) -> None:
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "ui.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        body = client.get("/api/settings").json()
        assert body["agent"]["every_n_days"] == 1
        body["agent"]["every_n_days"] = 2
        assert client.post("/api/settings", json=body).status_code == 200
        assert client.app.state.session.system.daily_agent_every_n_days == 2
        for bad in (0, -3, 1.5, True, "2"):
            payload = json.loads(json.dumps(body))
            payload["agent"]["every_n_days"] = bad
            assert client.post("/api/settings", json=payload).status_code == 422
        assert client.app.state.session.system.daily_agent_every_n_days == 2
        assert client.get("/api/settings").json()["agent"]["every_n_days"] == 2
        missing = json.loads(json.dumps(body))
        del missing["agent"]["every_n_days"]
        restored = client.post("/api/settings", json=missing)
        assert restored.status_code == 200
        assert restored.json()["agent"]["every_n_days"] == DEFAULT_EVERY_N_DAYS


def test_history_and_decisions_are_tk1_only(scenario: Scenario, tmp_path: Path) -> None:
    script = Script(
        [
            _json(reasoning="Первый день, поднимаю маржу домой."),
            _json(home_direction_margin=7, reasoning="Второй день чуть выше."),
        ]
    )
    engine, sim = _world(scenario, tmp_path, script)
    now = engine.clock.now
    cargo = _cargo(
        now,
        cargo_id="C-HIST",
        owner_company_id="ТК1",
        visibility=("ТК1",),
    )
    sim.add_cargo(cargo)
    truck = next(item for item in engine.trucks.values() if item.company_id == "ТК1")
    plan = plan_trip(engine, truck, cargo)
    assert plan is not None
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    try:
        sim.run_until(SECOND)
        first = json.loads(script.prompts[0].split("Данные ТК1:\n", 1)[1])
        second = json.loads(script.prompts[1].split("Данные ТК1:\n", 1)[1])
        assert [day["sim_date"] for day in first["history"]] == ["02.11.2026"]
        assert first["decisions"] == []
        assert first["history"][0]["parameters"]["home_direction_margin"] == 4
        assert first["history"][0]["deals"] >= 1
        assert [day["sim_date"] for day in second["history"]] == ["02.11.2026", "03.11.2026"]
        assert [row["sim_date"] for row in second["decisions"]] == ["02.11.2026"]
        change = next(item for item in second["decisions"][0]["changes"] if item["key"] == "home_direction_margin")
        assert change["before"] == 4
        assert change["after"] == 6
        assert "Первый день" in second["decisions"][0]["reasoning"]
        assert second["history"][1]["parameters"]["home_direction_margin"] == 6
        dumped = json.dumps(second, ensure_ascii=False)
        assert "ТК2" not in dumped
        assert "ТК3" not in dumped
        assert "Эксп2" not in dumped
        short = company_view(sim, NEXT_CLOSE, history_days=1)
        assert [day["sim_date"] for day in short["history"]] == ["03.11.2026"]
        assert all(row["sim_date"] == "03.11.2026" for row in short["decisions"])
    finally:
        engine.close()
    other = tmp_path / "other"
    other.mkdir()
    empty = Script(["не json", _json(reasoning="После отказа.")])
    engine2, sim2 = _world(scenario, other, empty)
    try:
        sim2.run_until(SECOND)
        later = json.loads(empty.prompts[1].split("Данные ТК1:\n", 1)[1])
        assert later["decisions"][0]["unchanged"] is True
        assert later["decisions"][0]["label"] == "без изменений"
        assert later["decisions"][0]["changes"][0]["before"] == later["decisions"][0]["changes"][0]["after"]
    finally:
        engine2.close()


class _MixedDays:
    def __init__(self) -> None:
        self.n = 0

    def complete(self, prompt: str) -> str:
        del prompt
        self.n += 1
        if self.n == 1:
            return _json(reasoning="Первый день поднимаю маржу.")
        if self.n == 2:
            return ""
        raise DailyAgentError("ошибка API (503)")


def test_chart_payload_keeps_flat_days_and_marks_api_errors(scenario: Scenario, tmp_path: Path) -> None:
    engine, sim = _world(scenario, tmp_path, _MixedDays())
    try:
        sim.run_until(THIRD_MORNING)
        page = build_company(sim, "ТК1")
        assert page is not None
        rows = page["parameter_journal"]
        assert [row["sim_date"] for row in rows] == ["02.11.2026", "03.11.2026", "04.11.2026"]
        assert [row["outcome"] for row in rows] == ["applied", "unchanged", "api_error"]
        assert [row["outcome_label"] for row in rows] == ["применено", "без изменений", "ошибка API"]
        assert rows[1]["reason"] == "пустой ответ"
        assert rows[2]["reason"] == "ошибка API (503)"
        assert rows[0]["seen"] == day_facts(sim, CLOSE, "ТК1").public()
        assert rows[1]["seen"] == day_facts(sim, NEXT_CLOSE, "ТК1").public()
        assert rows[2]["seen"] == day_facts(sim, FOURTH_CLOSE, "ТК1").public()
        for row in rows:
            assert set(row["seen"]) == {"profit_rub", "deals", "empty_km", "idle_hours"}
        home = [next(change for change in row["changes"] if change["key"] == "home_direction_margin") for row in rows]
        assert home[0]["before"] == 4 and home[0]["after"] == 6
        assert home[1]["before"] == home[1]["after"] == 6
        assert home[2]["before"] == home[2]["after"] == 6
        chart = page["parameter_chart"]
        assert chart == parameter_chart(list(sim.parameter_journal))
        assert chart["dates"] == ["02.11.2026", "03.11.2026", "04.11.2026"]
        assert [item["key"] for item in chart["series"]] == SCHEME_KEYS
        assert all(len(item["points"]) == 3 for item in chart["series"])
        window = next(item for item in chart["series"] if item["key"] == "wait__max")
        assert window["label"] == "«Ожидание»: окно до, мин"
        assert [point["value"] for point in window["points"]] == [20, 20, 20]
        assert all(point["flat"] for point in window["points"])
        series = chart["series"][0]
        assert series["label"] == "маржа направления домой"
        assert [point["flat"] for point in series["points"]] == [False, True, True]
        assert [point["error"] for point in series["points"]] == [False, False, True]
        assert [point["outcome"] for point in series["points"]] == ["applied", "unchanged", "api_error"]
        assert [point["value"] for point in series["points"]] == [6, 6, 6]
        other = build_company(sim, "ТК2")
        assert other is not None and other["parameter_chart"] == {"dates": [], "series": []}
        assert other["daily_call"] is None
    finally:
        engine.close()


class _Hold:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def complete(self, prompt: str) -> str:
        del prompt
        self.started.set()
        assert self.release.wait(30)
        return _json()


def test_snapshot_shows_the_daily_call_while_the_model_works(tmp_path: Path) -> None:
    hold = _Hold()
    session = LiveSession(tmp_path / "live.sqlite", seed=4)
    session.set_model(True)
    session.sim.daily_agent = DailyParameterAgent(hold, timeout_s=60)
    idle = session.snapshot()
    assert idle["daily_call"] is None
    worker = threading.Thread(target=lambda: session.tick(600), name="daily-call-test")
    worker.start()
    try:
        assert hold.started.wait(30)
        snap = session.snapshot()
        assert snap["daily_call"] == {"company_id": "ТК1", "sim_date": "02.11.2026"}
        assert snap["clock"]["sim_now"].startswith("2026-11-02T18:00:00")
        assert snap["clock"]["paused"] is False
        page = session.company("ТК1")
        assert page is not None
        assert page["daily_call"] == snap["daily_call"]
        assert page["clock"]["sim_now"].startswith("2026-11-02T18:00:00")
        assert session._daily_announced is True
        hold.release.set()
        worker.join(40)
        assert not worker.is_alive()
        done = session.snapshot()
        assert done["daily_call"] is None
        assert done["clock"]["sim_now"].startswith("2026-11-03T08:00:00")
        assert session.take_daily_announced() is True
        finished = session.company("ТК1")
        assert finished is not None
        assert finished["daily_call"] is None
        assert finished["parameter_journal"][0]["outcome"] == "applied"
        assert finished["parameter_journal"][0]["sim_date"] == "02.11.2026"
    finally:
        hold.release.set()
        worker.join(5)
        session.close()


def test_unspecified_model_switch_skips_the_call_and_still_closes_the_day(
    scenario: Scenario, tmp_path: Path
) -> None:
    """Настройка не задана — тот же конец дня, что при явном выключении: опрос снимается, вызова нет."""
    script = Script([_json()])
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "off.sqlite", run_id="off")
    sim = WorldSim(engine, GapRateProvider(), seed=4, daily_agent=DailyParameterAgent(script))
    script.sim = sim
    offer = Offer(
        offer_id="O-OPEN",
        cargo_id="C-OPEN",
        forwarder_id="Эксп1",
        carrier_id="ТК1",
        round=1,
        rate_rub=1,
        state="sent",
    )
    sim.offers[offer.offer_id] = offer
    try:
        assert sim.daily_enabled is False
        sim.run_until(MORNING)
        assert script.prompts == []
        assert sim.parameter_journal == []
        assert engine.clock.now == MORNING
        assert offer.state == "released"
        assert offer.reason == "day_end"
    finally:
        engine.close()


def test_model_switch_defaults_off_and_keeps_a_saved_on(tmp_path: Path) -> None:
    """Новая фирма и новый прогон без файла — выключено. Сохранённое true не затирается. Сброс выбор не возвращает."""
    kept = tmp_path / "kept"
    kept.mkdir()
    saved = kept / "model_switch.json"
    original = '{"enabled": true, "note": "user"}\n'
    saved.write_text(original, encoding="utf-8")
    kept_app = create_app(
        db_path=kept / "switch.sqlite",
        seed=4,
        autostart=False,
        settings_path=kept / "system_settings.json",
    )
    with TestClient(kept_app) as client:
        session = kept_app.state.session
        assert client.get("/api/state").json()["model_enabled"] is True
        assert session.sim.daily_enabled is True
        assert saved.read_text(encoding="utf-8") == original
        client.post("/api/sim/reset")
        assert client.get("/api/state").json()["model_enabled"] is True
        assert saved.read_text(encoding="utf-8") == original

    blank = tmp_path / "blank"
    blank.mkdir()
    untouched = blank / "model_switch.json"
    untouched.write_text("{}\n", encoding="utf-8")
    blank_app = create_app(
        db_path=blank / "switch.sqlite",
        seed=4,
        autostart=False,
        settings_path=blank / "system_settings.json",
    )
    with TestClient(blank_app) as client:
        assert client.get("/api/state").json()["model_enabled"] is False
        assert untouched.read_text(encoding="utf-8") == "{}\n"

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    app = create_app(
        db_path=fresh / "switch.sqlite",
        seed=4,
        autostart=False,
        settings_path=fresh / "system_settings.json",
    )
    switch_file = fresh / "model_switch.json"
    with TestClient(app) as client:
        session = app.state.session
        assert client.get("/api/state").json()["model_enabled"] is False
        assert session.sim.daily_enabled is False
        assert not switch_file.exists()
        script = Script([_json()])
        session.sim.daily_agent = DailyParameterAgent(script)
        script.sim = session.sim
        session.sim.run_until(MORNING)
        session._capture()
        assert script.prompts == []
        assert [item for item in session.journal if item["type"] == "parameters"] == []

        assert client.post("/api/sim/model", json={"enabled": True}).json() == {"model_enabled": True}
        assert session.sim.daily_enabled is True
        assert json.loads(switch_file.read_text(encoding="utf-8"))["enabled"] is True
        assert any(item["title"] == "Модель включена" for item in session.journal)
        client.post("/api/sim/reset")
        assert session.sim.daily_enabled is True
        assert client.get("/api/state").json()["model_enabled"] is True

        assert client.post("/api/sim/model", json={"enabled": False}).json() == {"model_enabled": False}
        assert json.loads(switch_file.read_text(encoding="utf-8"))["enabled"] is False
        client.post("/api/sim/reset")
        assert session.sim.daily_enabled is False
        assert client.get("/api/state").json()["model_enabled"] is False
    page = (Path(__file__).parents[1] / "src/tksim/web/static/index.html").read_text(encoding="utf-8")
    assert 'id="model-switch"' in page
    assert 'aria-checked="false"' in page
    assert "Модель: выкл" in page
