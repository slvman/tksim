"""График параметров на всю ось дат, под ним раскрытый день журнала."""

from __future__ import annotations

import html
import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
MAC_CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
if CHROME is None and MAC_CHROME.is_file():
    CHROME = str(MAC_CHROME)

pytestmark = pytest.mark.skipif(CHROME is None, reason="нужен chrome")


def _function(src: str, name: str) -> str:
    marker = f"function {name}("
    start = src.index(marker)
    depth = 0
    seen = False
    for index, char in enumerate(src[start:], start):
        if char == "{":
            depth += 1
            seen = True
        elif char == "}":
            depth -= 1
            if seen and depth == 0:
                return src[start : index + 1]
    raise AssertionError(name)


def _page(tmp_path: Path) -> Path:
    script = (STATIC / "model.js").read_text(encoding="utf-8")
    sparkline = _function(script, "sparkline")
    days = []
    for index, day in enumerate(range(2, 13)):
        opened = " open" if day == 12 else ""
        days.append(
            f"""<li class="param-day"><details data-date="{day:02d}.11.2026"{opened}>
              <summary><span class="param-date">{day:02d}.11.2026</span><span class="param-outcome">применено</span></summary>
              <p class="param-note">Видела: прибыль {index} ₽, сделки 1, порожние 2 км, простой 0,5 ч</p>
              <p class="param-note">Держу порог на {day:02d}.11.</p>
              <ul class="param-changes"><li>маржа направления домой: 4 → 6</li></ul>
            </details></li>"""
        )
    app_css = (STATIC / "app.css").as_uri()
    settings_css = (STATIC / "settings.css").as_uri()
    model_css = (STATIC / "model.css").as_uri()
    page = tmp_path / "chart.html"
    page.write_text(
        f"""<!DOCTYPE html>
<html lang="ru"><head>
<meta charset="utf-8">
<title>pending</title>
<link rel="stylesheet" href="{app_css}">
<link rel="stylesheet" href="{settings_css}">
<link rel="stylesheet" href="{model_css}">
</head>
<body class="settings-page model-page">
<header class="top"></header>
<div class="set-shell">
<nav class="set-nav"></nav>
<main class="set-main"><div class="set-page model-main"><form class="set-form">
<section class="set-card" id="sec-decisions">
  <header class="set-card-head"><div class="set-card-title"><h2>Решения по дням</h2></div></header>
  <div class="set-card-body model-decisions" id="parameter-journal-block">
    <div id="parameter-chart" class="param-chart"></div>
    <ol id="parameter-journal">{"".join(days)}</ol>
  </div>
</section>
<section class="set-card" id="sec-agent"><div class="set-card-body" style="height: 600px"></div></section>
</form></div></main>
</div>
<script>
const SVG_NS = "http://www.w3.org/2000/svg";
{sparkline}
const dates = Array.from({{length: 11}}, (_, i) => `${{String(i + 2).padStart(2, "0")}}.11.2026`);
const points = dates.map((sim_date, index) => ({{
  sim_date, value: index < 4 ? 4 : 6, error: index === 10,
}}));
const host = document.querySelector("#parameter-chart");
const table = document.createElement("table");
table.className = "param-sparks";
const row = document.createElement("tr");
const label = document.createElement("th");
label.textContent = "маржа направления домой";
const cell = document.createElement("td");
cell.append(sparkline(points, "#f5b7b1", 240, 36, 5));
row.append(label, cell);
const axis = document.createElement("tr");
const axisLabel = document.createElement("th");
axisLabel.textContent = "Дата";
const axisCell = document.createElement("td");
const datesRow = document.createElement("div");
datesRow.className = "param-dates";
for (const date of dates) {{
  const span = document.createElement("span");
  span.textContent = date.slice(0, 5);
  datesRow.append(span);
}}
axisCell.append(datesRow);
axis.append(axisLabel, axisCell);
table.append(row, axis);
host.append(table);
const opened = document.querySelector("details[open]");
opened.scrollIntoView({{block: "nearest", inline: "nearest"}});
const journal = document.querySelector("#parameter-journal");
const svg = document.querySelector("#parameter-chart td > svg");
svg.redraw();
const path = svg.querySelector("path");
const seen = opened.querySelector(".param-note");
const changes = opened.querySelector(".param-changes");
const jr = journal.getBoundingClientRect();
const sr = seen.getBoundingClientRect();
const cr = changes.getBoundingClientRect();
const vr = svg.getBoundingClientRect();
const pr = path.getBoundingClientRect();
const dr = svg.querySelector("circle").getBoundingClientRect();
const datesBox = datesRow.getBoundingClientRect();
const overlaps = (box) => box.height > 8 && box.top < jr.bottom - 2 && box.bottom > jr.top + 2;
document.title = JSON.stringify({{
  journalHeight: jr.height,
  seenVisible: overlaps(sr),
  changesVisible: overlaps(cr),
  seenText: seen.textContent,
  changeText: changes.textContent,
  svgWidth: vr.width,
  datesWidth: datesBox.width,
  pathWidth: pr.width,
  pathInsetLeft: pr.left - vr.left,
  pathInsetRight: vr.right - pr.right,
  dotWidth: dr.width,
  dotHeight: dr.height,
}});
</script>
</body></html>
""",
        encoding="utf-8",
    )
    return page


def _chrome_dump(page: Path, tmp_path: Path, *, attempt: int) -> tuple[str, str]:
    """Headless Chrome на CI иногда отдаёт пустой dump-dom (dbus/UPower) — вызывающий повторяет."""
    screenshot = tmp_path / f"chart-{attempt}.png"
    command = [
        CHROME or "google-chrome",
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--no-first-run",
        f"--user-data-dir={tmp_path / f'chrome-{attempt}'}",
        "--window-size=1400,900",
        "--virtual-time-budget=4000",
        f"--screenshot={screenshot}",
        "--dump-dom",
        page.as_uri(),
    ]
    process = subprocess.Popen(command, start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        dumped, error = process.communicate(timeout=12)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        dumped, error = process.communicate()
    return html.unescape(dumped), error


def test_line_spans_dates_and_day_disclosure_is_visible(tmp_path: Path) -> None:
    page = _page(tmp_path)
    dumped = ""
    error = ""
    title = "pending"
    for attempt in range(1, 4):
        dumped, error = _chrome_dump(page, tmp_path, attempt=attempt)
        if "<title>" not in dumped:
            continue
        title = dumped.split("<title>", 1)[1].split("</title>", 1)[0]
        if title and title != "pending":
            break
    assert "<title>" in dumped and title != "pending", error
    metrics = json.loads(title)
    assert metrics["journalHeight"] >= 160, metrics
    assert metrics["seenVisible"] is True, metrics
    assert metrics["changesVisible"] is True, metrics
    assert "Видела:" in metrics["seenText"]
    assert "4 → 6" in metrics["changeText"]
    assert metrics["svgWidth"] > 400, metrics
    assert metrics["pathWidth"] > metrics["datesWidth"] * 0.9, metrics
    assert metrics["pathInsetLeft"] < metrics["svgWidth"] * 0.08, metrics
    assert metrics["pathInsetRight"] < metrics["svgWidth"] * 0.08, metrics
    assert metrics["dotHeight"] > 4, metrics
    assert 0.7 <= metrics["dotWidth"] / metrics["dotHeight"] <= 1.35, metrics
