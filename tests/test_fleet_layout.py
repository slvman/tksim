"""Большой парк прокручивается до последней машины и сохраняет высоту панели."""

from __future__ import annotations

import html
import json
import os
import re
import signal
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_param_chart_layout import CHROME
from tksim.web.app import STATIC, create_app


@pytest.mark.skipif(CHROME is None, reason="нужен chrome")
@pytest.mark.parametrize("window_size", ["1440,900", "1280,740"])
def test_fleet_growth_keeps_last_truck_reachable(tmp_path: Path, window_size: str) -> None:
    app = create_app(db_path=tmp_path / "fleet.sqlite", autostart=False)
    with TestClient(app) as client:
        page = client.get("/").text
        state = client.get("/api/state").json()
    # Настоящие разметка, стили и SVG; обновления сервера заменены снимком и ростом парка.
    page = re.sub(r"<script\b[^>]*>.*?</script>", "", page, flags=re.DOTALL)
    page = re.sub(r'<link\b[^>]*href="https?://[^>]*>', "", page)
    page = page.replace("/static/", STATIC.as_uri() + "/")
    script = r"""
const dayStartSec = 8 * 3600;
const dayEndSec = 18 * 3600;
function unchanged() { return false; }
renderKpis();
const original = state.stats.fleet.trucks;
const first = original[0];
const others = original.filter(truck => truck.company_id !== first.company_id);
const results = [];
for (const count of [5, 100, 5]) {
  state.stats.fleet.trucks = [
    ...Array.from({length: count}, (_, i) => ({...first, id: `${first.company_id}-${i + 1}`})),
    ...others,
  ];
  renderFleet();
  renderFleet(); // Учесть ширину полосы прокрутки, если ОС выделяет ей место.
  fleetEl.scrollTop = fleetEl.scrollHeight;
  const fleet = fleetEl.getBoundingClientRect();
  const toolbar = document.querySelector('#panel-fleet .toolbar').getBoundingClientRect();
  results.push({
    count,
    overflow: getComputedStyle(fleetEl).overflowY,
    fleetHeight: fleetEl.clientHeight,
    contentHeight: fleetEl.scrollHeight,
    scrollTop: fleetEl.scrollTop,
    lastRowReachable: fleetEl.querySelector('svg').getBoundingClientRect().bottom <= fleet.bottom + 1,
    toolbarHeight: toolbar.height,
    toolbarVisible: toolbar.bottom <= fleet.top + 1,
  });
}
document.title = JSON.stringify(results);
"""
    page = page.replace(
        "</body>",
        f"<script>const state = {json.dumps(state)};</script>"
        f'<script src="{(STATIC / "format.js").as_uri()}"></script>'
        f'<script src="{(STATIC / "stats.js").as_uri()}"></script>'
        f"<script>{script}</script></body>",
    )
    target = tmp_path / "fleet.html"
    target.write_text(page, encoding="utf-8")
    dumped = error = ""
    # Первый холодный Chrome на занятом раннере иногда не успевает отдать DOM.
    for attempt in range(2):
        process = subprocess.Popen(
            [
                CHROME or "google-chrome",
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--no-first-run",
                f"--user-data-dir={tmp_path / f'chrome-{attempt}'}",
                f"--window-size={window_size}",
                "--virtual-time-budget=4000",
                "--dump-dom",
                target.as_uri(),
            ],
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            dumped, error = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            dumped, error = process.communicate()
        if re.search(r"<title>\[", dumped):
            break
    title = re.search(r"<title>(.*?)</title>", dumped)
    assert title is not None and title.group(1).startswith("["), error
    results = json.loads(html.unescape(title.group(1)))
    assert len(results) == 3
    for result in results:
        assert result["fleetHeight"] >= 40, result
        assert result["lastRowReachable"], result
        assert result["toolbarVisible"] and result["toolbarHeight"] >= 12, result
        if result["contentHeight"] > result["fleetHeight"]:
            assert result["overflow"] == "auto", result
            assert result["scrollTop"] > 0, result
        if result["count"] == 100:
            assert result["contentHeight"] > result["fleetHeight"], result
    assert results[0] == results[2]  # Уменьшение парка возвращает панели исходную высоту.
