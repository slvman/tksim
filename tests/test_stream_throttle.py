"""Кадры /api/stream перечитывают данные не чаще раза в секунду на вид, действия пользователя — сразу."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.web.app import create_app

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"


def _between(text: str, start: str, end: str) -> str:
    head = text.index(start)
    return text[head : text.index(end, head + len(start))]


def _static(tmp_path, *names: str) -> list[str]:
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        return [client.get(f"/static/{name}").text for name in names]


def test_dashboard_stream_goes_through_throttle(tmp_path):
    js, fmt = _static(tmp_path, "app.js", "format.js")
    assert "function throttle(" in fmt
    assert "function throttle(" not in js
    assert "applySnapshot(JSON.parse(event.data), true);" in js
    body = _between(js, "function applySnapshot(", "\nfunction ")
    for direct in ("loadEvents(", "loadDialogs(", "loadThread(", "loadCargo("):
        assert direct not in body
    for soon in ("eventsSoon(!live)", "dialogsSoon(!live)", "threadSoon(!live)", "cargoSoon(!live)"):
        assert soon in body
    for name, fn in (("eventsSoon", "loadEvents"), ("dialogsSoon", "loadDialogs")):
        assert f"const {name} = throttle({fn});" in js
    assert 'filterCompany.addEventListener("change", () => eventsSoon(true));' in js
    assert 'dialogCompany.addEventListener("change", () => dialogsSoon(true));' in js


def test_company_stream_goes_through_throttle(tmp_path):
    js, fmt = _static(tmp_path, "company.js", "format.js")
    assert "function throttle(" in fmt
    assert "function throttle(" not in js
    assert "const refreshSoon = throttle(refresh);" in js
    assert "const cargoSoon = throttle(() => openCargoId && cargoDialog.open && loadCargo(openCargoId));" in js
    body = _between(js, "stream.onmessage = () => {", "};")
    assert "refreshSoon();" in body
    assert not re.search(r"\b(refresh|openThread|openCargo)\(", body)
    assert js.rstrip().endswith("refreshSoon();")


THROTTLE_RUN = """
const src = require("fs").readFileSync(process.argv[2], "utf8");
eval(src.match(/function throttle[\\s\\S]*?\\n}\\n/)[0]);
const t0 = performance.now();
const at = () => Math.round(performance.now() - t0);
const starts = [];
let inFlight = 0;
let overlap = 0;
const run = throttle(async () => {
  starts.push(at());
  inFlight += 1;
  if (inFlight > 1) overlap += 1;
  await new Promise((done) => setTimeout(done, 450));
  inFlight -= 1;
}, 300);
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
(async () => {
  let lastCall = 0;
  for (let i = 0; i < 20; i += 1) {
    lastCall = at();
    run();
    await sleep(40);
  }
  await sleep(1000);
  const quiet = starts.length;
  run(true);
  await sleep(30);
  console.log(JSON.stringify({ starts: starts.slice(0, quiet), overlap, lastCall, urgent: starts.length - quiet }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
@pytest.mark.parametrize("name", ["format.js"])
def test_throttle_leading_trailing_no_overlap(tmp_path, name):
    script = tmp_path / "run.js"
    script.write_text(THROTTLE_RUN, encoding="utf-8")
    out = subprocess.run(
        ["node", str(script), str(STATIC / name)], capture_output=True, text=True, check=True, timeout=30
    ).stdout
    result = json.loads(out)
    starts = result["starts"]
    assert starts[0] < 30
    assert all(b - a >= 290 for a, b in zip(starts, starts[1:]))
    assert result["lastCall"] <= starts[-1] <= result["lastCall"] + 450 + 50
    assert result["overlap"] == 0
    assert result["urgent"] == 1
