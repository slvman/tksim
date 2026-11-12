"""Ревью: конечные числа, доступность API во время вызова модели, предел истории агента."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from test_company_settings import _app, _body
from test_phase1_sim import _cargo
from test_review_sim_regressions import _book
from test_round_trip_memory import _sim
from tksim.agents.daily import MAX_PROMPT_DATA_CHARS, build_prompt, company_view
from tksim.scenario import ScenarioError, load_scenario, scenario_path


@pytest.mark.parametrize("endpoint", ["system", "company"])
def test_settings_wait_does_not_block_health_or_snapshots(tmp_path, monkeypatch, endpoint):
    app = _app(tmp_path)
    with TestClient(app) as client:
        session = app.state.session
        path = "/api/settings" if endpoint == "system" else "/api/companies/ТК1/settings"
        body = client.get(path).json() if endpoint == "system" else _body(client, "ТК1")
        method = "update_system" if endpoint == "system" else "update_company"
        original = getattr(session, method)
        entered = threading.Event()

        def update(*args):
            entered.set()
            return original(*args)

        monkeypatch.setattr(session, method, update)
        # Сетевой вызов дневного агента держит _world и отпускает замок снимков.
        session._world.acquire()
        with ThreadPoolExecutor(max_workers=3) as pool:
            save = pool.submit(client.post, path, json=body)
            try:
                assert entered.wait(2)
                health = pool.submit(client.get, "/health")
                state = pool.submit(client.get, "/api/state")
                assert health.result(timeout=2).status_code == 200
                assert state.result(timeout=2).status_code == 200
                assert not save.done()
            finally:
                session._world.release()
            assert save.result(timeout=2).status_code == 200


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "1e309"])
@pytest.mark.parametrize(
    "field", ["cost_rub_per_km", "margin_pct", "cancel_rating_penalty", "delivery_rating_increment", "empty_cost_rub_per_km", "carrier_per_day"]
)
def test_nonfinite_json_rejected_without_mutating_file_or_world(tmp_path, field, bad):
    app = _app(tmp_path)
    with TestClient(app) as client:
        company = field in {"cost_rub_per_km", "margin_pct", "cancel_rating_penalty", "delivery_rating_increment"}
        path = "/api/companies/ТК1/settings" if company else "/api/settings"
        body = _body(client, "ТК1") if company else client.get(path).json()
        assert client.post(path, json=body).status_code == 200
        setting_file = tmp_path / ("companies.json" if company else "system.json")
        before = setting_file.read_bytes()
        scenario = app.state.session.engine.scenario
        target = body if company else body["movement" if field == "empty_cost_rub_per_km" else "cargo"]
        target[field] = "BAD_NUMBER"
        raw = json.dumps(body).replace('"BAD_NUMBER"', bad)
        response = client.post(path, content=raw, headers={"content-type": "application/json"})
        assert response.status_code == 422
        assert setting_file.read_bytes() == before
        assert app.state.session.engine.scenario is scenario
        app.state.session.step()
        assert client.get("/api/state").status_code == 200


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
@pytest.mark.parametrize(
    "setting", ["cost_rub_per_km = 75", "empty_cost_rub_per_km = 60", "carrier_per_day = 2.0", "margin_pct = 15"]
)
def test_nonfinite_scenario_is_rejected(tmp_path, setting, bad):
    source = scenario_path().read_text()
    assert setting in source
    path = tmp_path / "scenario.toml"
    path.write_text(source.replace(setting, setting.split(" = ")[0] + " = " + bad, 1))
    with pytest.raises(ScenarioError):
        load_scenario(path)


def _message(sim, cargo_id, text, when):
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo_id, title=cargo_id)
    assert dialog is not None
    sent = sim.bus.send(
        conversation_id=dialog.conversation_id, sender="Эксп1", recipient="ТК1", text=text, envelope=None
    )
    sent.sim_at = when
    sim.bus.close(dialog.conversation_id)


def test_agent_detail_history_respects_window_and_preserves_totals(engine):
    sim = _sim(engine)
    cargo = _cargo(engine.clock.now, owner_company_id="ТК1", price_rub=12000)
    plan = _book(sim, cargo)
    engine.advance_to(plan.unload_end)
    sim._refresh()
    engine.advance_to(engine.clock.now + timedelta(days=7))
    engine.advance_to(engine.clock.now + timedelta(days=1, hours=-9))
    _message(sim, "old", "OLD_DIALOG", plan.unload_end)
    _message(sim, "new", "RECENT_DIALOG", engine.clock.now)
    view = company_view(sim, engine.clock.now, history_days=1)
    assert "OLD_DIALOG" not in json.dumps(view)
    assert "RECENT_DIALOG" in json.dumps(view)
    assert view["deals"] == []
    assert len(view["history"]) == 1
    assert view["money"]["earned_rub"] == sim.earned_profit("ТК1")
    longer = company_view(sim, engine.clock.now, history_days=9)
    assert longer["deals"] and "OLD_DIALOG" in json.dumps(longer)


def test_agent_prompt_stays_bounded_under_dense_history(engine):
    sim = _sim(engine)
    for index in range(150):
        _message(sim, str(index), f"message-{index}:" + "x" * 3000, engine.clock.now)
    prompt = build_prompt(sim, engine.clock.now, history_days=1)
    payload = prompt.split("Данные ТК1:\n")[1]
    assert len(payload) <= MAX_PROMPT_DATA_CHARS
    data = json.loads(payload)
    assert data["omitted"]["dialogs"] > 0
    assert data["dialogs"][-1]["messages"][0]["text"].startswith("message-149:")
    assert data["dialogs"][-1]["messages"][0]["text_truncated"]
    assert data["money"]["earned_rub"] == sim.earned_profit("ТК1")


def test_legacy_home_bias_overlay_loads_without_exposing_dead_setting(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        settings = client.get("/api/settings").json()
        assert "home_origin_bias" not in settings["cargo"]
        settings["cargo"]["home_origin_bias"] = 12
        (tmp_path / "system.json").write_text(json.dumps(settings))
        app.state.session.reset()
        assert "home_origin_bias" not in client.get("/api/settings").json()["cargo"]
        assert 'data-key="cargo.home_origin_bias"' not in client.get("/settings").text
        app.state.session.step()
