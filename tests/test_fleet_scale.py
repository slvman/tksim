"""Шкала «Парка»: рабочий час ×2, нерабочий ×1/5, подписи дня не наезжают."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"

RUN = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const DAY_MS = 86400000;
const HOUR_MS = 3600000;
const MSK_MS = 3 * HOUR_MS;
const FLEET_DAY_WEIGHT = 2;
const FLEET_NIGHT_WEIGHT = 1 / 5;
function pick(name) {
  const marker = `function ${name}(`;
  const start = src.indexOf(marker);
  if (start < 0) throw new Error(name);
  let depth = 0;
  let seen = false;
  for (let i = start; i < src.length; i += 1) {
    const ch = src[i];
    if (ch === "{") { depth += 1; seen = true; }
    else if (ch === "}") {
      depth -= 1;
      if (seen && depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error(name);
}
eval([
  "mskMidnight", "mskSodMs", "fleetIsWork", "fleetClock", "fleetHourShort", "fleetTimeScale", "fleetAxisPieces",
].map(pick).join("\n"));

const x0 = 50;
const x1 = 750;
const span = x1 - x0;
const from = Date.parse("2026-11-01T15:30:00+03:00");
const to = Date.parse("2026-11-06T15:30:00+03:00");
const start = 8 * 3600;
const end = 18 * 3600;
const X = fleetTimeScale(from, to, x0, x1, start, end);
const at = (iso) => Date.parse(iso);
const width = (a, b) => X(at(b)) - X(at(a));
const linear = span / (5 * 24);
const work = width("2026-11-04T10:00:00+03:00", "2026-11-04T11:00:00+03:00");
const night = width("2026-11-04T23:00:00+03:00", "2026-11-05T00:00:00+03:00");
const late = width("2026-11-04T22:00:00+03:00", "2026-11-04T23:00:00+03:00");
const early = width("2026-11-05T02:00:00+03:00", "2026-11-05T03:00:00+03:00");
const afterClose = width("2026-11-04T18:00:00+03:00", "2026-11-04T19:00:00+03:00");
const cross = width("2026-11-04T17:00:00+03:00", "2026-11-04T19:00:00+03:00");
let prev = X(from);
let monotonic = true;
for (let t = from; t <= to; t += HOUR_MS / 2) {
  const x = X(t);
  if (x + 1e-9 < prev) monotonic = false;
  prev = x;
}
const fit = 40 / 19;
const pieces = fleetAxisPieces(from, to, x0, x1, start, end);
const bands = pieces.filter((piece) => piece.kind === "on" || piece.kind === "off").sort((a, b) => a.x - b.x);
let gap = 0;
let cursor = x0;
for (const band of bands) {
  gap = Math.max(gap, Math.abs(band.x - cursor));
  cursor = band.x + band.w;
}
gap = Math.max(gap, Math.abs(cursor - x1));
const dates = pieces.filter((piece) => piece.kind === "date");
const hours = pieces.filter((piece) => piece.kind === "hour");
let nearest = Infinity;
for (const date of dates) {
  for (const hour of hours) nearest = Math.min(nearest, Math.abs(hour.x - date.x));
}
const fullOn = pieces.filter((piece) => piece.kind === "on" && piece.w > work * 9);
const fullOff = pieces.filter((piece) => piece.kind === "off" && piece.w > night * 13);
const X9 = fleetTimeScale(from, to, x0, x1, 9 * 3600, 17 * 3600 + 1800);
const day9 = X9(at("2026-11-04T10:00:00+03:00")) - X9(at("2026-11-04T09:00:00+03:00"));
const night9 = X9(at("2026-11-04T19:00:00+03:00")) - X9(at("2026-11-04T18:00:00+03:00"));
const alt = fleetAxisPieces(from, to, x0, x1, 9 * 3600, 17 * 3600 + 1800);
console.log(JSON.stringify({
  ends: [X(from), X(to)],
  monotonic,
  work, night, late, early, afterClose, cross, linear, fit,
  gap,
  dates: dates.length,
  hours: hours.map((piece) => piece.text),
  nearest,
  onOff: fullOn.length ? fullOff[0].w / fullOn[0].w : null,
  ratio9: day9 / night9,
  altHours: [...new Set(alt.filter((piece) => piece.kind === "hour").map((piece) => piece.text))],
  sameOff: bands.some((band) => band.kind === "off" && X(at("2026-11-04T22:00:00+03:00")) >= band.x - 1e-6 && X(at("2026-11-05T06:00:00+03:00")) <= band.x + band.w + 1e-6),
}));
"""


def _source() -> str:
    return (STATIC / "stats.js").read_text(encoding="utf-8")


def test_fleet_svg_uses_weighted_scale() -> None:
    src = _source()
    body = src.split("function fleetSvg(", 1)[1].split("\nfunction ", 1)[0]
    assert "fleetTimeScale(" in body
    assert "fleetAxisSvg(" in body
    assert "((t - from) / (to - from))" not in body
    assert 'class="fleet-on"' in src
    assert 'class="fleet-off"' in src
    assert 'class="fleet-hour"' in src
    assert "FLEET_DAY_WEIGHT = 2" in src
    assert "FLEET_NIGHT_WEIGHT = 1 / 5" in src
    # Высота шапки та же: строка дат не раздувает панель.
    assert "room - 18 - 19" in src


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
def test_work_hour_is_ten_times_a_night_hour(tmp_path: Path) -> None:
    script = tmp_path / "fleet-scale.js"
    script.write_text(RUN, encoding="utf-8")
    out = subprocess.run(["node", str(script), str(STATIC / "stats.js")], check=True, capture_output=True, text=True)
    got = json.loads(out.stdout)
    assert got["ends"] == [50, 750]
    assert got["monotonic"] is True
    assert got["work"] / got["night"] == pytest.approx(10)
    assert got["late"] == pytest.approx(got["night"])
    assert got["early"] == pytest.approx(got["night"])
    assert got["afterClose"] == pytest.approx(got["night"])
    assert got["cross"] == pytest.approx(got["work"] + got["night"])
    # Окно заполнено целиком, поэтому час ≈ ×2,1 и ×1/5 от линейного, отношение ровно 10.
    assert got["work"] / got["linear"] == pytest.approx(got["fit"])
    assert got["night"] / got["linear"] == pytest.approx(got["fit"] / 10)
    assert got["gap"] < 0.05
    assert got["dates"] >= 4
    assert got["hours"].count("08") >= 3
    assert got["hours"].count("18") >= 3
    assert got["nearest"] > 30
    assert got["onOff"] == pytest.approx((14 / 5) / 20)
    assert got["ratio9"] == pytest.approx(10)
    assert got["altHours"] == ["09", "17:30"]
    # Старое окно 22:00–06:00 лежит внутри одной нерабочей полосы 18:00–08:00, не отдельно.
    assert got["sameOff"] is True
