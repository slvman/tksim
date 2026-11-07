"""Собранный wheel запускается вне checkout, без tests/ и scenario.toml рядом с cwd."""

import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path


def test_wheel_and_sdist_include_runtime_resources(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = tmp_path / "source"
    source.mkdir()
    for name in ("src", "data", "tests"):
        shutil.copytree(root / name, source / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("pyproject.toml", "scenario.toml", "README.md", ".gitignore"):
        shutil.copyfile(root / name, source / name)
    # Синтетические локальные файлы проверяют исключения и в чистом CI.
    for name in (".env", ".env.local", "secrets.toml", "system_settings.json", "company_settings.json"):
        (source / name).write_text("distribution-test-sentinel")
    dist = tmp_path / "dist"
    subprocess.run(
        ["uv", "build", "--out-dir", str(dist)], cwd=source, check=True, capture_output=True, text=True, timeout=90
    )
    wheel = next(dist.glob("*.whl"))
    installed = tmp_path / "installed"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(installed)
    with tarfile.open(next(dist.glob("*.tar.gz"))) as archive:
        names = archive.getnames()
        local_only = {".env", "secrets.toml", "system_settings.json", "company_settings.json"}
        assert not any(Path(name).name in local_only or Path(name).name.startswith(".env.") for name in names)
        for suffix in ("/scenario.toml", "/data/cargo_directions.json", "/tests/fixtures/average_prices_demo.json"):
            assert any(name.endswith(suffix) for name in names)
    script = r"""
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import tksim
assert Path(tksim.__file__).is_relative_to(sys.argv[1])
from fastapi.testclient import TestClient
from tksim.scenario import load_scenario
from tksim.cargo.directions import load_cargo_directions
from tksim.rates.snapshot import open_default_provider
from tksim.web.app import create_app
from tksim.resources import runtime_dir
from tksim.web.settings import system_settings_path
from tksim.web.company_settings import company_settings_path
scenario = load_scenario()
assert scenario.path.is_file()
assert load_cargo_directions(scenario)
assert not open_default_provider().demo
assert open_default_provider(Path.cwd() / "empty-rates").demo
app = create_app(db_path=Path.cwd() / "smoke.sqlite", seed=4, autostart=False)
with TestClient(app) as client:
    for url in ("/health", "/", "/settings", "/static/app.js", "/api/state"):
        assert client.get(url).status_code == 200, url
    app.state.session.step()
    assert app.state.session.sim.cargos
    body = client.get("/api/settings").json()
    body["cargo"]["carrier_per_day"] = 2.5
    assert client.post("/api/settings", json=body).status_code == 200
    body = client.get("/api/companies/ТК1/settings").json()
    for key in ("id", "name", "kind", "companies", "cities", "fleet_pending"):
        body.pop(key, None)
    body["cost_rub_per_km"] = 76
    assert client.post("/api/companies/ТК1/settings", json=body).status_code == 200
    app.state.session.reset()
    assert app.state.session.engine.scenario.cargo.carrier_per_day == 2.5
    assert app.state.session.engine.scenario.find_company("ТК1").cost_rub_per_km == 76
assert system_settings_path() == runtime_dir() / "system_settings.json"
assert company_settings_path() == runtime_dir() / "company_settings.json"
assert system_settings_path().is_file() and company_settings_path().is_file()
assert not list(Path(sys.argv[1]).rglob("*settings.json"))
"""
    env = {**os.environ, "TKSIM_HOME": str(tmp_path / "user-home")}
    env.pop("OPENAI_API_KEY", None)
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(installed)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
