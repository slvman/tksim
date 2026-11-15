"""Журнал карточки груза: на строке только время, дата — отдельная серая строка."""

import json
import re
import shutil
import subprocess
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.web.app import create_app
from tksim.web.feed import _card_date, _card_time, _journal_short, _merge_replies
from tksim.world.clock import MSK

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"
TIME = re.compile(r"^\d{2}:\d{2}$")
DAY = re.compile(r"^\d{2}\.\d{2}$")

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")

DATE_HARNESS = r"""
const fs = require("fs");
function el(tag) {
  return {
    tag,
    className: "",
    textContent: "",
    children: [],
    append() {},
    addEventListener() {},
  };
}
const document = { createElement: (tag) => el(tag) };
eval(fs.readFileSync(process.argv[2], "utf8"));
const src = fs.readFileSync(process.argv[3], "utf8");
eval(src.match(/function groupRounds\([\s\S]*?\n}\n/)[0]);
const offer = "Эксп2 → ТК3: предлагаю 143 675 (маржа 9 171 (6%) — отказ: низкая ставка. Готов от 154 378 (рейс 113 960 + порож. 22 848 (408 км) + маржа 17 570 (12.84%)";
const events = [
  { id: "a", type: "message", card_date: "04.11", card_time: "17:37", card_title: offer, detail: { round: 2 } },
  { id: "b", type: "message", card_date: "05.11", card_time: "08:00", card_title: "Эксп2 → ТК3: ещё в силе", detail: { round: 2 } },
  { id: "c", type: "cargo", card_date: "05.11", card_time: "08:01", card_title: "Доставлен" },
  { id: "d", type: "cargo", card_date: "05.11", card_time: "08:05", card_title: "Сделка" },
];
function walk(pieces) {
  const lines = [];
  for (const piece of pieces) {
    if (piece.kind === "date") lines.push({ kind: "date", className: journalDateItem(piece.text).className, text: piece.text });
    else if (piece.kind === "row") lines.push({ kind: "row", text: `${piece.row.card_time} ${piece.row.card_title}` });
    else lines.push({ kind: "round", inner: walk(piece.inner) });
  }
  return lines;
}
const flat = walk(journalPieces(events, false));
const grouped = walk(journalPieces(events, true));
console.log(JSON.stringify({ flat, grouped }));
"""


def test_card_time_is_clock_only_and_date_is_separate():
    today = date(2026, 11, 3)
    assert _card_date("2026-11-03T00:30:00+03:00") == "03.11"
    assert _card_time("2026-11-03T00:30:00+03:00", today) == "00:30"
    assert _card_date("2026-11-02T21:30:00+00:00") == "03.11"
    assert _card_time("2026-11-02T21:30:00+00:00", today) == "00:30"
    assert _card_date("2026-11-02T23:59:00+03:00") == "02.11"
    assert _card_time("2026-11-02T23:59:00+03:00", today) == "23:59"
    assert _card_date("2026-11-02T20:59:00+00:00") == "02.11"
    assert _card_time("2026-11-02T20:59:00+00:00", today) == "23:59"


def test_journal_offer_line_text():
    """Строка предложения: без ₽, «рейс» вместо «база», километры после рублей, процент без хвостовых нулей."""
    offer = _journal_short(
        "Моя ставка 143\u00a0675 ₽.",
        {"type": "offer", "rate_rub": 143_675, "price_rub": 152_846, "margin_pct": 6, "margin_rub": 9_171, "rate_basis": "ceiling"},
    )
    reply = _journal_short(
        "Отказ: низкая ставка. Готов от 154\u00a0378 ₽.",
        {
            "type": "decline",
            "loaded_cost_rub": 113_960,
            "empty_km": 408,
            "empty_cost_rub": 22_848,
            "margin_pct": 12.8424,
            "margin_rub": 17_570,
        },
    )
    rows = [
        {
            "id": "m1",
            "sim_at": "2026-11-04T17:37:00+03:00",
            "type": "message",
            "title": "Эксп2 → ТК3: Моя ставка",
            "card_title": f"Эксп2 → ТК3: {offer}",
            "detail": {"kind": "offer", "sender": "Эксп2", "recipient": "ТК3", "conversation_id": "c1"},
        },
        {
            "id": "m2",
            "sim_at": "2026-11-04T17:40:00+03:00",
            "type": "message",
            "title": "ТК3 → Эксп2: Отказ",
            "card_title": f"ТК3 → Эксп2: {reply}",
            "detail": {"kind": "decline", "sender": "ТК3", "recipient": "Эксп2", "conversation_id": "c1"},
        },
    ]
    merged = _merge_replies(rows)
    line = f"17:37 {merged[0]['card_title']}"
    assert line.replace("\u00a0", " ") == (
        "17:37 Эксп2 → ТК3: предлагаю 143 675 (маржа 9 171 (6%) — отказ: низкая ставка. "
        "Готов от 154 378 (рейс 113 960 + порож. 22 848 (408 км) + маржа 17 570 (12.84%)"
    )
    assert "₽" not in line
    assert "база" not in line and "цена" not in line and "порожний" not in line
    fresh = _journal_short("Новая ставка 85\u00a0000 ₽ (было 80\u00a0000 ₽).", {"type": "offer", "margin_rub": 1_000, "margin_pct": 10.50, "rate_basis": "margin"})
    assert fresh.replace("\u00a0", " ") == "Предлагаю 85 000 (было 80 000) (маржа 1 000 (10.5%)"
    same = _journal_short("Ставка прежняя: 85\u00a0000 ₽.", {"type": "offer", "margin_rub": 1_000, "margin_pct": 10})
    assert same.replace("\u00a0", " ").startswith("Предлагаю 85 000 (прежняя) (маржа 1 000 (10%)")
    plain = _journal_short(
        "Готов от 10\u00a0000 ₽.",
        {"type": "quote", "loaded_cost_rub": 10_000, "empty_km": 0, "empty_cost_rub": 0, "margin_rub": 1_200, "margin_pct": 12, "via_round": True},
    )
    assert plain.replace("\u00a0", " ") == "Готов от 10 000 (рейс 10 000 + маржа 1 200 (12% к себестоимости плеча) + круг"
    assert "порож" not in plain


def test_multiday_cargo_card_shows_date_for_past_days(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        start = session.sim.engine.clock.start.date()
        for _ in range(80):
            session.tick(5)
            now = datetime.fromisoformat(client.get("/api/state").json()["clock"]["sim_now"]).astimezone(MSK)
            if (now.date() - start).days >= 2:
                break
        now = datetime.fromisoformat(client.get("/api/state").json()["clock"]["sim_now"]).astimezone(MSK)
        assert (now.date() - start).days >= 2
        mixed = 0
        for cargo_id in session.sim.cargos:
            rows = client.get(f"/api/cargos/{cargo_id}").json()["events"]
            days = set()
            for row in rows:
                moment = datetime.fromisoformat(row["sim_at"]).astimezone(MSK)
                assert TIME.match(row["card_time"]), row
                assert DAY.match(row["card_date"]), row
                assert row["card_time"] == f"{moment:%H:%M}"
                assert row["card_date"] == f"{moment:%d.%m}"
                assert row["card_date"] not in row["card_time"]
                days.add(moment.date() == now.date())
            mixed += days == {True, False}
        assert mixed
        for page in ("/static/app.js", "/static/company.js"):
            js = client.get(page).text
            assert "${row.card_time} ${cityText(row.card_title || row.title)}" in js
            assert "journalPieces(" in js
            assert "clockTime(row.sim_at)} ${cityText(row.card_title" not in js
        css = client.get("/static/app.css").text
        assert ".journal-date" in css and "var(--muted)" in css
        assert ".chat-log li.journal-date" in css
        for page in ("/static/app.js", "/static/company.js"):
            js = client.get(page).text
            assert "journalPieces(messages, false)" in js
            assert "journalDateItem(piece.text)" in js
            assert "message.card_time" in js
            assert "when(message.sim_at)" not in js or "message.card_time ||" in js


CHAT_DATE_HARNESS = r"""
const fs = require("fs");
function el(tag) {
  return {
    tag,
    className: "",
    textContent: "",
    id: "",
    dataset: {},
    children: [],
    append(...nodes) { this.children.push(...nodes); },
    addEventListener() {},
    setAttribute() {},
  };
}
const document = { createElement: (tag) => el(tag) };
eval(fs.readFileSync(process.argv[2], "utf8"));
const messages = [
  { id: "m1", sender: "Эксп1", card_date: "04.11", card_time: "17:37", text: "Груз C-1", envelope: { type: "ask_price" } },
  { id: "m2", sender: "ТК1", card_date: "05.11", card_time: "08:00", text: "Готов от 10 000 ₽.", envelope: { type: "quote" } },
  { id: "m3", sender: "Эксп1", card_date: "05.11", card_time: "08:05", text: "Моя ставка 10 000 ₽.", envelope: { type: "offer" } },
];
const pieces = journalPieces(messages, false);
const lines = pieces.map((piece) => {
  if (piece.kind === "date") return { kind: "date", className: journalDateItem(piece.text).className, text: piece.text };
  return { kind: "row", text: `${piece.row.card_time} ${piece.row.sender}`, reply: true };
});
console.log(JSON.stringify(lines));
"""


@needs_node
def test_dialog_chat_gray_date_separator_when_the_day_changes(tmp_path):
    path = tmp_path / "chat-dates.js"
    path.write_text(CHAT_DATE_HARNESS, encoding="utf-8")
    out = subprocess.run(
        ["node", str(path), str(STATIC / "format.js")],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    lines = json.loads(out.stdout)
    assert [line["kind"] for line in lines] == ["date", "row", "date", "row", "row"]
    assert lines[0] == {"kind": "date", "className": "journal-date", "text": "04.11"}
    assert lines[2] == {"kind": "date", "className": "journal-date", "text": "05.11"}
    assert lines[1]["text"] == "17:37 Эксп1"
    assert lines[3]["text"] == "08:00 ТК1"
    assert lines[4]["text"] == "08:05 Эксп1"


@needs_node
def test_gray_date_separator_when_the_day_changes(tmp_path):
    path = tmp_path / "dates.js"
    path.write_text(DATE_HARNESS, encoding="utf-8")
    out = subprocess.run(
        ["node", str(path), str(STATIC / "format.js"), str(STATIC / "app.js")],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    result = json.loads(out.stdout)
    flat = result["flat"]
    assert [line["kind"] for line in flat] == ["date", "row", "date", "row", "row", "row"]
    assert flat[0] == {"kind": "date", "className": "journal-date", "text": "04.11"}
    assert flat[2] == {"kind": "date", "className": "journal-date", "text": "05.11"}
    assert flat[1]["text"].startswith("17:37 Эксп2 → ТК3: предлагаю 143 675 ")
    assert "04.11" not in flat[1]["text"] and "05.11" not in flat[1]["text"]
    assert flat[3]["text"].startswith("08:00 ")
    grouped = result["grouped"]
    assert grouped[0]["text"] == "04.11"
    assert grouped[1]["kind"] == "round"
    assert [line["kind"] for line in grouped[1]["inner"]] == ["row", "date", "row"]
    assert grouped[1]["inner"][1] == {"kind": "date", "className": "journal-date", "text": "05.11"}
    assert grouped[2]["kind"] == "date" and grouped[2]["text"] == "05.11"
    assert grouped[3]["text"].startswith("08:01 ")
    assert grouped[4]["text"].startswith("08:05 ")
