"""Снимок средних ставок: загрузка, запасной демо-источник, съём без сети."""

import json
from pathlib import Path

import pytest

from tksim.rates.__main__ import run
from tksim.rates.capture import AuthError, capture, directions, flatten_average_prices, write_snapshot
from tksim.rates.provider import FixtureRateProvider
from tksim.rates.quote import mean_spread
from tksim.rates.snapshot import SnapshotRateProvider, latest_snapshot_path, open_default_provider, rates_status
from tksim.rates.token import TokenError, load_token, redact
from tksim.scenario import load_scenario
from tksim.web.app import create_app

SECRET = "super-secret-token"
SCENARIO = load_scenario()


def _api(average: float = 33620, per_km: float = 41, upper: float = 66, bottom: float = 36) -> dict:
    return {
        "Data": [
            {
                "DateFrom": "2026-10-30",
                "DateTo": "2026-10-30",
                "Prices": {"AveragePrice": 1, "UpperPrice": 2, "BottomPrice": 0},
                "PricesInRub": {"AveragePrice": 1},
            },
            {
                "DateFrom": "2026-10-31",
                "DateTo": "2026-10-31",
                "Prices": {"AveragePrice": per_km, "UpperPrice": upper, "BottomPrice": bottom},
                "PricesInRub": {"AveragePrice": average},
            },
        ],
        "Distance": 820,
        "WithNDS": False,
    }


class Script:
    def __init__(self, prefix: list[tuple[int, dict | None]] | None = None) -> None:
        self.prefix = list(prefix or [])
        self.calls: list[tuple[str, dict]] = []
        self.pauses: list[float] = []

    def __call__(self, path: str, body: dict) -> tuple[int, dict | None]:
        self.calls.append((path, body))
        if self.prefix:
            return self.prefix.pop(0)
        return 200, _api()

    def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)


def test_directions_are_the_seventy_two_ordered_pairs() -> None:
    pairs = directions(SCENARIO)
    assert len(pairs) == 72
    assert len(set(pairs)) == 72
    assert all(origin != dest for origin, dest in pairs)


def test_flatten_keeps_the_latest_period_and_root_distance() -> None:
    flat = flatten_average_prices(_api())
    assert flat is not None
    assert flat["PricesInRub"]["AveragePrice"] == 33620
    assert flat["Distance"] == 820
    assert flat["WithNDS"] is False
    assert flatten_average_prices({"Data": []}) is None


def test_capture_stores_spread_and_never_the_token(tmp_path: Path) -> None:
    script = Script()
    document, report = capture(
        SCENARIO,
        transport=script,
        secret=SECRET,
        captured_on="2026-11-01",
        sleep=script.sleep,
    )
    assert len(script.calls) == 72
    assert script.pauses == []
    path, body = script.calls[0]
    assert path == "/priceline/license/v1/average_prices"
    assert set(body) == {"From", "To", "CarType", "Tonnage", "WithNds", "RoundTrip"}
    assert body["CarType"] == "tent"
    assert body["Tonnage"] == 20
    assert body["WithNds"] is False
    assert body["RoundTrip"] is False
    assert len(document["lanes"]) == 72
    assert document["demo"] is False
    assert document["volume_m3"] == 82
    assert document["missing"] == []
    lane = document["lanes"][0]
    assert lane["average_rub"] == 33620
    assert lane["upper_rub_per_km"] - lane["bottom_rub_per_km"] == 30
    written = write_snapshot(tmp_path, document)
    text = written.read_text(encoding="utf-8")
    assert SECRET not in text
    assert SECRET not in report
    provider = SnapshotRateProvider.from_path(written)
    quote = provider.quote(from_city_id=lane["from_city_id"], to_city_id=lane["to_city_id"], body_type="tent", weight_t=20)
    assert quote.demo is False
    assert quote.average_rub == 33620
    assert quote.spread_rub_per_km == 30
    assert mean_spread(provider.lane_quotes()) == 30
    assert provider.quote(from_city_id=1, to_city_id=1, body_type="tent", weight_t=7).source == "gap"


def test_retry_then_skip_and_stop_on_monthly_limit() -> None:
    script = Script(
        [
            (500, {"reason": f"сбой {SECRET}"}),
            (200, _api()),
            (400, {"reason": f"направление {SECRET}"}),
            (429, {"reason": f"лимит {SECRET}"}),
            (429, {"reason": f"лимит {SECRET}"}),
            (429, {"reason": f"лимит {SECRET}"}),
            (429, {"reason": f"лимит {SECRET}"}),
        ]
    )
    document, report = capture(
        SCENARIO,
        transport=script,
        secret=SECRET,
        captured_on="2026-11-01",
        sleep=script.sleep,
    )
    assert script.pauses == [2.0, 2.0, 4.0, 8.0]
    assert len(script.calls) == 7
    assert len(document["lanes"]) == 1
    assert len(document["missing"]) == 71
    assert document["missing"][0]["reason"] == "направление …"
    assert document["missing"][1]["reason"] == "лимит …"
    assert SECRET not in report
    assert "пропущено 71" in report


def test_auth_failure_is_not_retried() -> None:
    script = Script([(401, {"reason": f"токен {SECRET}"})])
    with pytest.raises(AuthError) as caught:
        capture(SCENARIO, transport=script, secret=SECRET, captured_on="2026-11-01", sleep=script.sleep)
    assert SECRET not in str(caught.value)
    assert script.pauses == []
    assert len(script.calls) == 1


def test_snapshot_with_extra_spb_lanes_still_loads(tmp_path: Path) -> None:
    """Старый снимок на 10 городов не ломает прогон: лишние направления игнорируются в среднем."""
    from tksim.sim.runner import WorldSim
    from tksim.world.engine import WorldEngine

    doc = json.loads(_document(average=222))
    doc["lanes"].append(
        {
            "from_city_id": 3611,
            "to_city_id": 1,
            "average_rub_per_km": 52,
            "upper_rub_per_km": 56,
            "bottom_rub_per_km": 48,
            "average_rub": 36920,
            "distance_km": 710,
        }
    )
    path = tmp_path / "average_prices_2026-11-01.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    provider = SnapshotRateProvider.from_path(path)
    assert provider.quote(from_city_id=3611, to_city_id=80, body_type="tent", weight_t=20).average_rub == 222
    assert provider.quote(from_city_id=3611, to_city_id=1, body_type="tent", weight_t=20).average_rub == 36920
    engine = WorldEngine(SCENARIO, seed=3, db_path=tmp_path / "extra.sqlite")
    sim = WorldSim(engine, provider, seed=3)
    assert sim._mean_spread is not None
    engine.close()


def test_snapshot_beats_demo_and_missing_file_falls_back(tmp_path: Path) -> None:
    assert open_default_provider(tmp_path).demo is True
    assert rates_label(open_default_provider(tmp_path)) == "демо-ставки"
    early = tmp_path / "average_prices_2026-10-01.json"
    late = tmp_path / "average_prices_2026-11-01.json"
    early.write_text(_document(average=111), encoding="utf-8")
    late.write_text(_document(average=222), encoding="utf-8")
    assert latest_snapshot_path(tmp_path) == late
    provider = open_default_provider(tmp_path)
    assert isinstance(provider, SnapshotRateProvider)
    assert provider.captured_on == "2026-11-01"
    quote = provider.quote(from_city_id=3611, to_city_id=80, body_type="tent", weight_t=20)
    assert quote.average_rub == 222
    assert quote.demo is False
    assert rates_label(provider) == "снимок ATI 2026-11-01"
    with pytest.raises(ValueError):
        SnapshotRateProvider(json.loads(_document(average=1).replace('"demo": false', '"demo": true')))
    with pytest.raises(ValueError):
        FixtureRateProvider(json.loads(_document(average=1)))


def test_dashboard_names_the_snapshot(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    provider = SnapshotRateProvider(json.loads(_document(average=222)))
    monkeypatch.setattr("tksim.web.session.open_default_provider", lambda: provider)
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        state = client.get("/api/state").json()
    assert state["rates"] == "average_prices"
    assert state["rates_captured_on"] == "2026-11-01"
    assert state["rates_label"] == "снимок ATI 2026-11-01"


def test_token_comes_from_env_or_secrets_file_and_not_from_argv(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("ATI_TOKEN", raising=False)
    with pytest.raises(TokenError):
        load_token(tmp_path)
    (tmp_path / "secrets.toml").write_text('ati_token = "from-file"\n', encoding="utf-8")
    assert load_token(tmp_path) == "from-file"
    monkeypatch.setenv("ATI_TOKEN", SECRET)
    assert load_token(tmp_path) == SECRET
    assert redact(f"Bearer {SECRET} and {SECRET}", SECRET) == "Bearer … and …"
    with pytest.raises(SystemExit) as caught:
        run(["--token", "nope"])
    assert caught.value.code == 2

    def fake_capture(scenario, **kwargs):
        assert kwargs["secret"] == SECRET
        return json.loads(_document(average=10)), f"отчёт {SECRET}"

    monkeypatch.setattr("tksim.rates.__main__.capture", fake_capture)
    monkeypatch.setattr("tksim.rates.__main__.repo_root", lambda: tmp_path)
    assert run(["--dir", str(tmp_path / "out")]) == 0
    captured = capsys.readouterr()
    assert SECRET not in captured.out
    assert SECRET not in captured.err
    written = (tmp_path / "out" / "average_prices_2026-11-01.json").read_text(encoding="utf-8")
    assert SECRET not in written

    monkeypatch.delenv("ATI_TOKEN", raising=False)
    (tmp_path / "secrets.toml").unlink()
    assert run(["--dir", str(tmp_path / "empty")]) == 1
    assert "ATI_TOKEN" in capsys.readouterr().err
    assert not (tmp_path / "empty").exists()


def rates_label(provider) -> str:
    return rates_status(provider)["label"]


def _document(average: float) -> str:
    return json.dumps(
        {
            "demo": False,
            "source": "average_prices",
            "vat_basis": "without_vat",
            "body_type": "tent",
            "tonnage_t": 20,
            "volume_m3": 82,
            "captured_on": "2026-11-01",
            "lanes": [
                {
                    "from_city_id": 3611,
                    "to_city_id": 80,
                    "average_rub_per_km": 40,
                    "upper_rub_per_km": 44,
                    "bottom_rub_per_km": 36,
                    "average_rub": average,
                    "distance_km": 820,
                }
            ],
            "missing": [],
        }
    )
