"""Скорость машины — параметр блока «Движение» на странице системы, по умолчанию 70 км/ч."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from test_phase1_sim import _cargo
from tksim.scenario import Scenario, load_scenario, scenario_path
from tksim.sim.planner import TripPlan, plan_trip
from tksim.web.app import create_app
from tksim.web.session import LiveSession
from tksim.web.settings import SystemSettings
from tksim.web.snapshot import trip_segments
from tksim.world.engine import WorldEngine
from tksim.world.movement import DEFAULT_TRUCK_SPEED_KMH, add_work, movement_seconds, work_between
from tksim.world.routing import travel_seconds


def test_fresh_scenario_and_settings_default_to_70() -> None:
    scenario = load_scenario()
    assert DEFAULT_TRUCK_SPEED_KMH == 70
    assert scenario.speed_kmh == 70
    assert "speed_kmh = 70" in scenario_path().read_text(encoding="utf-8")
    assert SystemSettings.from_scenario(scenario).speed_kmh == 70


def test_scenario_and_settings_without_the_key_stay_at_70(tmp_path: Path) -> None:
    source = scenario_path().read_text(encoding="utf-8")
    bare = tmp_path / "scenario.toml"
    bare.write_text(source.replace("speed_kmh = 70\n", "", 1), encoding="utf-8")
    assert load_scenario(bare).speed_kmh == 70

    body = SystemSettings.from_scenario(load_scenario()).to_dict()
    del body["movement"]["speed_kmh"]
    path = tmp_path / "system_settings.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    session = LiveSession(tmp_path / "missing.sqlite", seed=1, settings_path=path)
    try:
        assert session.system.speed_kmh == 70
        assert session.engine.scenario.speed_kmh == 70
        assert "speed_kmh" not in json.loads(path.read_text(encoding="utf-8"))["movement"]
    finally:
        session.close()


def test_speed_control_is_on_the_system_movement_block(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "page.sqlite",
        seed=4,
        autostart=False,
        settings_path=tmp_path / "none.json",
    )
    with TestClient(app) as client:
        page = client.get("/settings").text
        block = page.split('id="sec-move"', 1)[1].split('id="sec-cargo"', 1)[0]
        assert "Движение и затраты" in block
        assert 'data-key="movement.speed_kmh"' in block
        assert 'data-unit="км/ч"' in block
        tag = block.split('id="speed-kmh"', 1)[1].split(">", 1)[0]
        assert "min=" not in tag and "max=" not in tag
        company = client.get("/company/ТК1/settings").text
        assert "movement.speed_kmh" not in company
        assert "speed_kmh" not in client.get("/api/companies/ТК1/settings").json()
        assert client.get("/api/settings").json()["movement"]["speed_kmh"] == 70


def _haul(scenario: Scenario, speed: int, db: Path) -> tuple[TripPlan, int]:
    tuned = replace(scenario, speed_kmh=speed)
    engine = WorldEngine(tuned, seed=1, db_path=db)
    try:
        truck = engine.trucks["ТК1-1"]
        assert truck.city == "msk"
        cargo = _cargo(engine.clock.now)
        plan = plan_trip(engine, truck, cargo)
        assert plan is not None and plan.deadhead_km == 0
        assert engine._travel_seconds("msk", "kzn") == travel_seconds(tuned, "msk", "kzn")
        segments = trip_segments(plan, cargo)
        move = next(item for item in segments if item["kind"] == "move" and item["empty"] is False)
        assert (move["origin"], move["dest"]) == ("msk", "kzn")
        start = datetime.fromisoformat(move["start"])
        end = datetime.fromisoformat(move["end"])
        span = work_between(start, end, day_start=tuned.day_start, day_end=tuned.day_end)
        assert span == travel_seconds(tuned, "msk", "kzn") == movement_seconds(plan.loaded_km, speed)
        return plan, span
    finally:
        engine.close()


def _map_point(scenario: Scenario, plan: TripPlan, after_s: int) -> tuple[float, float]:
    """Доля пути, как positionOf на карте: рабочие секунды отрезка, прямая между городами."""
    start = plan.load_end
    kwargs = {"day_start": scenario.day_start, "day_end": scenario.day_end}
    total = work_between(start, plan.arrive_dest, **kwargs)
    probe = add_work(start, after_s, **kwargs)
    done = work_between(start, probe, **kwargs)
    ratio = min(1.0, done / total)
    origin = scenario.city("msk")
    dest = scenario.city("kzn")
    return (
        origin.lat + (dest.lat - origin.lat) * ratio,
        origin.lon + (dest.lon - origin.lon) * ratio,
    )


def test_changed_speed_changes_travel_time_and_map_position(scenario: Scenario, tmp_path: Path) -> None:
    slow_plan, slow = _haul(scenario, 70, tmp_path / "slow.sqlite")
    fast_plan, fast = _haul(scenario, 140, tmp_path / "fast.sqlite")
    assert fast < slow
    assert abs(fast * 2 - slow) <= 1
    two_hours = 2 * 3600
    slow_lat, slow_lon = _map_point(scenario, slow_plan, two_hours)
    fast_lat, fast_lon = _map_point(scenario, fast_plan, two_hours)
    kazan = scenario.city("kzn")
    assert abs(fast_lat - kazan.lat) < abs(slow_lat - kazan.lat)
    assert abs(fast_lon - kazan.lon) < abs(slow_lon - kazan.lon)


def test_non_positive_speed_keeps_the_last_value_and_does_not_divide(tmp_path: Path) -> None:
    assert movement_seconds(700, 70) == 10 * 3600
    assert movement_seconds(700, 0) == movement_seconds(700, 70)
    assert movement_seconds(700, -40) == movement_seconds(700, 70)
    assert movement_seconds(0, 0) == 0

    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        body = client.get("/api/settings").json()
        body["movement"]["speed_kmh"] = 90
        saved = client.post("/api/settings", json=body)
        assert saved.status_code == 200
        assert saved.json()["movement"]["speed_kmh"] == 90
        for bad in (0, -5, True):
            broken = json.loads(json.dumps(body))
            broken["movement"]["speed_kmh"] = bad
            rejected = client.post("/api/settings", json=broken)
            assert rejected.status_code == 422
            assert "Скорость, км/ч" in rejected.json()["detail"]
            assert json.loads(path.read_text(encoding="utf-8"))["movement"]["speed_kmh"] == 90
            assert client.app.state.session.engine.scenario.speed_kmh == 90
            assert client.app.state.session.engine._travel_seconds("msk", "kzn") == travel_seconds(
                replace(load_scenario(), speed_kmh=90), "msk", "kzn"
            )
