"""Карточка груза: переписка размечена раундами, шаблонные «нет» скрыты, журнал сворачивается по раундам."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.web.app import create_app

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")


def test_card_messages_carry_offer_round(tmp_path):
    app = create_app(db_path=tmp_path / "round.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        for _ in range(40):
            session.tick(5)
            if any(
                len({session.sim.offers[row["detail"]["offer_id"]].round
                     for row in client.get(f"/api/cargos/{cargo_id}").json()["events"]
                     if row["type"] == "message"})
                > 1
                for cargo_id in session.sim.cargos
            ):
                break
        rounds_by_cargo = {}
        for cargo_id in session.sim.cargos:
            events = client.get(f"/api/cargos/{cargo_id}").json()["events"]
            messages = [row for row in events if row["type"] == "message"]
            for row in messages:
                offer = session.sim.offers[row["detail"]["offer_id"]]
                assert row["detail"]["round"] == offer.round
            for row in events:
                if row["type"] != "message":
                    assert "round" not in row["detail"]
            rounds_by_cargo[cargo_id] = {row["detail"]["round"] for row in messages}
        assert any(len(rounds) > 1 for rounds in rounds_by_cargo.values())


HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
function el(tag) {
  return {
    tag,
    children: [],
    className: "",
    textContent: "",
    title: "",
    href: "",
    append(...nodes) { this.children.push(...nodes); },
    addEventListener(_type, fn) { this.onClick = fn; },
    replaceChildren() {},
  };
}
const document = { createElement: (tag) => el(tag) };
const opened = [];
function openCargo(id) { opened.push(["cargo", String(id)]); }
function openTrip(id) { opened.push(["trip", String(id)]); }
function fire(node) {
  node.onClick({ button: 0, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } });
}
function tableBits(table) {
  const bits = [];
  const walk = (node) => {
    if (!node) return;
    if (node.textContent) bits.push(node.textContent);
    for (const child of node.children || []) walk(child);
  };
  walk(table);
  return bits.join(" | ");
}
function cellText(td) {
  if (td.textContent) return td.textContent;
  return (td.children || []).map((child) => child.textContent || "").join("");
}
function tableRows(table) {
  const body = (table.children || []).find((node) => node.tag === "tbody");
  return (body.children || []).map((tr) => (tr.children || []).map(cellText));
}
eval(fs.readFileSync(process.argv[3], "utf8"));
const pick = (name) => src.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}\\n`))[0];
const cityName = (code) => code;
setLabels({ searching: "поиск", delivered: "доставлен", expired: "срок вышел", carriage: "перевозка", own_fleet: "свой парк" });
const out = {};
eval([pick("groupRounds"), pick("roundSummary")].join("\n") + `
out.group = groupRounds;
out.summary = roundSummary;
`);

const base = {
  id: "C-1", state: "searching", close_reason: null, price_rub: 100, weight_t: 20, visibility: ["Эксп1"],
  origin: "msk", dest: "kzn",
  created_at: "2026-11-04T09:53:00+03:00", load_deadline: "2026-11-13T09:53:00+03:00",
};
const deal = { id: "D-1", kind: "carriage", customer_id: "Э", carrier_id: "Т", truck_id: "Т-1", money: [], pair_cargo_id: "C-2", pair_deal_id: "D-2" };
const trip = {
  truck_id: "Т-1", loaded_km: 626, deadhead_km: 120, depart_at: "2026-11-04T10:00:00+03:00",
  load_start: "2026-11-05T09:30:00+03:00", arrive_dest: "2026-11-05T16:26:00+03:00",
};
const msg = (id, round, kind, extra = {}) => ({ id, type: "message", card_time: "10:00", detail: { round, kind, ...extra } });
const plain = (id) => ({ id, type: "cargo", card_time: "10:00", detail: {} });
const events = [plain("a"), msg("m1", 1, "offer"), msg("m2", 1, "decline"), plain("b"), msg("m3", 3, "offer"), msg("m4", 3, "ready"), msg("m5", 1, "decline"), msg("m6", null, "offer")];
const grouped = out.group(events);
const asks = [
  msg("q1", 1, "ask_price", { reply_kind: "quote" }),
  msg("q2", 1, "ask_price", { reply_kind: "decline" }),
  msg("q3", 1, "ask_price"),
];
const card = { ...base, deal, trip };
const facts = cargoFacts(card);
const dealLink = facts.find((row) => row[0] === "Сделка")[1];
const tripLink = facts.find((row) => row[0] === "Рейс")[1];
fire(dealLink);
fire(tripLink);
const pendingMoney = [
  { company_id: "Эксп1", role: "forwarder", revenue_rub: 200, cost_rub: 150, profit_rub: 50, cost_kind: "carrier_rate", recognized: false },
  { company_id: "ТК1", role: "carrier", revenue_rub: 150, cost_rub: 120, profit_rub: 30, cost_kind: "run_cost", recognized: false, empty_km: 120, empty_cost_rub: 960, empty_from: "msk", empty_to: "kzn" },
];
const roundPending = {
  carrier_id: "ТК1", recognized: false, revenue_rub: 150, cost_rub: 1080, profit_rub: -930, margin_pct: -86.1,
  legs: [
    { kind: "loaded", cargo_id: "C-1", origin: "msk", dest: "kzn", revenue_rub: 150, cost_rub: 120, profit_rub: 30, recognized: false },
    { kind: "empty", cargo_id: "C-1", origin: "rnd", dest: "msk", empty_km: 314, revenue_rub: 0, cost_rub: 960, profit_rub: -960, recognized: false },
  ],
};
const raised = {
  ...base,
  price_rub: 120000,
  initial_price_rub: 95000,
  events: [
    { type: "message", sim_at: "2026-11-04T10:30:00+03:00", detail: { price_rub: 50000, kind: "offer" } },
    { type: "cargo", sim_at: "2026-11-04T12:00:00+03:00", detail: { previous_price_rub: 110000, price_rub: 120000 } },
  ],
};
console.log(JSON.stringify({
  head: cargoHeadText(base),
  headPlanned: cargoHeadText({ ...base, trip }),
  headSpan: cargoHeadText({ ...base, trip: { ...trip, load_end: "2026-11-06T09:30:00+03:00" } }),
  expired: cargoHeadText({ ...base, state: "expired", close_reason: "expired" }),
  headRaised: cargoHeadText(raised),
  headNoPrice: cargoHeadText({ ...base, price_rub: null }),
  headZero: cargoHeadText({ ...base, price_rub: 0 }),
  headFlat: cargoHeadText({
    ...base,
    price_rub: 100000,
    events: [{ type: "cargo", sim_at: "2026-11-04T11:00:00+03:00", detail: { previous_price_rub: 80000, price_rub: 100000 } }],
  }),
  headBlind: cargoHeadText({
    ...base,
    price_rub: 120000,
    events: [{ type: "cargo", sim_at: "2026-11-04T11:00:00+03:00", detail: { previous_price_rub: null, price_rub: 120000 } }],
  }),
  seen: cargoSeenText(base),
  seenNone: cargoSeenText({ ...base, visibility: [] }),
  dealHref: dealLink.href,
  dealText: dealLink.textContent,
  tripHref: tripLink.href,
  tripText: tripLink.textContent,
  opened,
  moneyPending: tableBits(cardMoneyTable(pendingMoney)),
  moneyZero: tableBits(cardMoneyTable([pendingMoney[0], { ...pendingMoney[1], empty_km: 0, empty_cost_rub: 0 }])),
  moneyEarned: tableBits(cardMoneyTable(pendingMoney.map((line) => ({ ...line, recognized: true })))),
  moneyPerDay: tableBits(cardMoneyTable(pendingMoney, { depart_at: "2026-11-04T10:00:00+03:00", unload_end: "2026-11-06T10:00:00+03:00" })),
  moneyHalfDay: tableBits(cardMoneyTable(pendingMoney, { depart_at: "2026-11-04T10:00:00+03:00", unload_end: "2026-11-04T22:00:00+03:00" })),
  moneyNoSpan: tableBits(cardMoneyTable(pendingMoney, { depart_at: "2026-11-04T10:00:00+03:00", unload_end: "2026-11-04T10:00:00+03:00" })),
  moneyLossDay: tableBits(cardMoneyTable([{ ...pendingMoney[0], profit_rub: -30 }], { depart_at: "2026-11-04T10:00:00+03:00", unload_end: "2026-11-06T10:00:00+03:00" })),
  moneyRoundDay: tableBits(cardMoneyTable([{ ...pendingMoney[0], profit_rub: 100 }], { depart_at: "2026-11-04T10:00:00+03:00", unload_end: "2026-11-07T10:00:00+03:00" })),
  roundText: tableBits(cardRoundTable(roundPending, "C-1")),
  roundPerDay: tableBits(cardRoundTable({ ...roundPending, profit_rub: 80, depart_at: "2026-11-04T10:00:00+03:00", unload_end: "2026-11-06T10:00:00+03:00" }, "C-1")),
  roundRunningRows: tableRows(cardRoundTable({
    carrier_id: "ТК1", recognized: false, revenue_rub: 0, cost_rub: 0, profit_rub: 190, margin_pct: 1,
    legs: [
      { kind: "empty", cargo_id: "C-1", origin: "msk", dest: "kzn", empty_km: 10, revenue_rub: 0, cost_rub: 100, profit_rub: -100, recognized: false },
      { kind: "loaded", cargo_id: "C-1", origin: "kzn", dest: "sam", revenue_rub: 400, cost_rub: 150, profit_rub: 250, recognized: false },
      { kind: "empty", cargo_id: "C-2", origin: "sam", dest: "nnov", empty_km: 4, revenue_rub: 0, cost_rub: 40, profit_rub: -40, recognized: false },
      { kind: "loaded", cargo_id: "C-2", origin: "nnov", dest: "msk", revenue_rub: 200, cost_rub: 120, profit_rub: 80, recognized: false },
    ],
  }, "C-1")),
  roundGapRows: tableRows(cardRoundTable({
    carrier_id: "ТК1", recognized: false, revenue_rub: 0, cost_rub: 0, profit_rub: 15, margin_pct: 1,
    legs: [
      { kind: "loaded", cargo_id: "C-1", origin: "msk", dest: "kzn", revenue_rub: 10, cost_rub: 0, profit_rub: 10, recognized: false },
      { kind: "loaded", cargo_id: "C-X", origin: "kzn", dest: "sam", revenue_rub: 0, cost_rub: 0, profit_rub: null, recognized: false },
      { kind: "loaded", cargo_id: "C-2", origin: "sam", dest: "msk", revenue_rub: 5, cost_rub: 0, profit_rub: 5, recognized: false },
    ],
  }, "C-1")),
  roundEmptyRows: tableRows(cardRoundTable({
    carrier_id: "ТК1", recognized: false, revenue_rub: 0, cost_rub: 0, profit_rub: 0, margin_pct: null, legs: [],
  }, "C-1")),
  dealPaired: cardDealText({ deal, trip }),
  dealRound: cardDealText({ deal: { ...deal, round_trip: { legs: [] } }, trip }),
  dealOwn: cardDealText({ deal: { ...deal, kind: "own_fleet", pair_cargo_id: null }, trip: null }),
  trip: cardTripText(trip),
  margins: [
    lineMarginPct({ role: "forwarder", revenue_rub: 200, cost_rub: 150, profit_rub: 50 }),
    lineMarginPct({ role: "carrier", revenue_rub: 150, cost_rub: 120, profit_rub: 30 }),
    lineMarginPct({ role: "carrier", revenue_rub: 0, cost_rub: 0, profit_rub: 0 }),
  ],
  pct: [pctOne(5.04), pctOne(12), pctOne(-31.1), pctOne(null)],
  grouped: grouped.map((item) => (item.row ? item.row.id : { round: item.round, ids: item.rows.map((row) => row.id) })),
  summary: out.summary(grouped[1]),
  summaryReady: out.summary(grouped[3]),
  summaryAsks: out.summary({ round: 1, rows: asks }),
}));
"""

SNAPSHOT = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const body = src.match(/function applySnapshot\([\s\S]*?\n}\n/)[0];
const calls = [];
const make = new Function("calls", `
  const renderError = () => {}, renderSpeeds = () => {}, renderCompanies = () => {}, renderMapStructure = () => {};
  const renderTrips = () => {}, renderCargos = () => {}, renderFreight = () => {}, fillCompanyFilter = () => {};
  const cityByCode = new Map(), companyById = new Map();
  const document = { querySelector: () => ({}) };
  const performance = { now: () => 0 };
  const eventsSoon = () => calls.push("events"), dialogsSoon = () => calls.push("dialogs");
  const threadSoon = () => calls.push("thread"), cargoSoon = () => calls.push("cargo");
  let state = null, anchorPerf = 0, journalSeq = 0, dialogsSeq = 0, openCargoId = "C-1", openThreadId = null;
  const cargoDialog = { open: true }, threadDialog = { open: false };
  const journalRows = [1], dialogRows = [1];
  ${body}
  return applySnapshot;
`);
const apply = make(calls);
const next = (j, d) => ({ clock: { sim_now: "x" }, cities: [], companies: [], journal_seq: j, dialogs_seq: d, rates_label: "" });
const result = {};
const count = () => calls.filter((c) => c === "cargo").length;
apply(next(1, 1), true);
result.both = count();
calls.length = 0;
apply(next(2, 1), true);
result.journalOnly = count();
calls.length = 0;
apply(next(2, 2), true);
result.dialogsOnly = count();
calls.length = 0;
apply(next(2, 2), true);
result.same = count();
console.log(JSON.stringify(result));
"""


def _node(tmp_path, script: str) -> dict:
    path = tmp_path / "run.js"
    path.write_text(script, encoding="utf-8")
    out = subprocess.run(
        ["node", str(path), str(STATIC / "app.js"), str(STATIC / "format.js")],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    return json.loads(out)


@needs_node
def test_card_head_facts_and_rounds(tmp_path):
    result = _node(tmp_path, HARNESS)
    # Направление, даты без слов, ставка числом, номер в скобках. Вторая строка — только «Видят».
    assert result["head"] == "msk → kzn · 04.11 - 13.11 · 100 ₽ (C-1)"
    assert result["headPlanned"] == "msk → kzn · 05.11 · 100 ₽ (C-1)"
    assert result["headSpan"] == "msk → kzn · 05.11 - 06.11 · 100 ₽ (C-1)"
    assert "(" not in result["head"].split("(C-1")[0]
    assert result["headRaised"] == (
        "msk → kzn · 04.11 - 13.11 · 120\u00a0000 ₽ (95\u00a0000 ₽) (C-1)"
    )
    assert result["headNoPrice"] == "msk → kzn · 04.11 - 13.11 (C-1)"
    assert result["headZero"] == result["headNoPrice"]
    assert result["headBlind"] == "msk → kzn · 04.11 - 13.11 · 120\u00a0000 ₽ (C-1)"
    assert result["headFlat"] == "msk → kzn · 04.11 - 13.11 · 100\u00a0000 ₽ (C-1)"
    assert "(" not in result["headFlat"].split("(C-1")[0]
    assert result["seen"] == "Видят Эксп1"
    assert result["seenNone"] == "Видят —"
    for head in (
        result["head"],
        result["headPlanned"],
        result["headSpan"],
        result["expired"],
        result["headRaised"],
        result["headNoPrice"],
        result["headFlat"],
        result["headBlind"],
    ):
        assert not re.search(r"\d\d:\d\d", head)
        assert "поиск" not in head and "видят" not in head.lower()
        assert "погрузка" not in head and "создан" not in head and "ставка" not in head
        assert head.endswith("(C-1)")
    assert result["headRaised"].index("120") < result["headRaised"].index("(95")
    for head in (result["headNoPrice"], result["headZero"]):
        assert "₽" not in head
    assert result["expired"] == result["head"]
    assert result["dealHref"].endswith("?cargo=C-1")
    assert result["tripHref"].endswith("?trip=C-1")
    assert result["dealText"] == result["dealPaired"]
    assert result["tripText"] == result["trip"]
    assert result["opened"] == [["cargo", "C-1"], ["trip", "C-1"]]
    assert "Расход на пор.пробег" in result["moneyPending"]
    assert "₽/день" in result["moneyPending"]
    assert "960" in result["moneyPending"]
    assert "Эксп1" in result["moneyPending"] and "экспедитор" not in result["moneyPending"]
    assert "ТК1 · " not in result["moneyPending"]
    for blob in (result["moneyPending"], result["moneyZero"], result["moneyEarned"], result["roundText"]):
        assert "ожидается" not in blob
    # Знак «₽» в ячейках денег не пишется: он только в шапке «₽/день».
    assert "₽" not in result["moneyPending"].replace("₽/день", "")
    assert "порожний" not in result["moneyPending"]
    # 50 и 30 ₽ за двое суток — +25 и +15; за 12 часов — вдвое больше. Ноль часов — прочерк.
    assert "+25" in result["moneyPerDay"] and "+15" in result["moneyPerDay"]
    assert "+100" in result["moneyHalfDay"] and "+60" in result["moneyHalfDay"]
    assert "₽/день" in result["moneyNoSpan"] and "+25" not in result["moneyNoSpan"]
    assert "−15" in result["moneyLossDay"]
    assert "+33" in result["moneyRoundDay"]
    assert "+40" in result["roundPerDay"] and "₽/день" in result["roundPerDay"]
    # Нарастающий итог идёт по строкам круга: −100, +150, +110, +190. Строка без прибыли не обнуляет хвост.
    assert [row[4] for row in result["roundRunningRows"]] == ["−100", "+150", "+110", "+190", "+190"]
    assert [row[3] for row in result["roundRunningRows"][:-1]] == ["−100", "+250", "−40", "+80"]
    assert [row[4] for row in result["roundGapRows"]] == ["+10", "—", "+15", "+15"]
    assert result["roundEmptyRows"][-1][4] == "—"
    assert "Прибыль нарастающим итогом" in result["roundText"]
    assert "—" in result["moneyZero"] and "960" not in result["moneyZero"]
    assert "заработано" in result["moneyEarned"]
    flat_round = result["roundText"].replace("\xa0", "").replace("\u202f", "").replace(" ", "")
    assert "порожний пробег" in result["roundText"] and "rnd → msk" in result["roundText"]
    assert "314" in flat_round and "960" in flat_round and "₽" in result["roundText"]
    # Пара словами — только если суммы круга нет; машина — в строке рейса.
    assert result["dealPaired"] == "D-1 · перевозка Э → Т · в круг с C-2, сделка D-2"
    assert result["dealRound"] == "D-1 · перевозка Э → Т"
    assert result["dealOwn"] == "D-1 · свой парк Т · Т-1"
    assert result["trip"].startswith("Т-1 · 626 км + 120 км порожний · выезд ")
    assert result["trip"].endswith(" · прибытие 05.11 16:26")
    # Маржа как в правилах: экспедитор — к цене, ТК — к себестоимости.
    assert result["margins"] == [25, 25, None]
    assert result["pct"] == ["5,0 %", "12,0 %", "−31,1 %", "—"]
    assert result["grouped"] == [
        "a",
        {"round": 1, "ids": ["m1", "m2", "m5"]},
        "b",
        {"round": 3, "ids": ["m3", "m4"]},
        "m6",
    ]
    assert result["summary"] == "Раунд 1 · 10:00 · сообщений: 3 · отказы: 2"
    assert result["summaryReady"] == "Раунд 3 · 10:00 · сообщений: 2 · готовы: 1"
    # Запрос цены с ответом — одна строка, но два сообщения.
    assert result["summaryAsks"] == "Раунд 1 · 10:00 · сообщений: 5 · ставки ТК: 1 · отказы: 1"


def test_card_initial_rate_is_ladder_start(tmp_path):
    """Обрезанный журнал не подменяет начальную ставку промежуточным повышением."""
    from dataclasses import replace
    from datetime import timedelta

    from tksim.cargo.ladder import Ladder
    from tksim.cargo.model import Cargo

    app = create_app(db_path=tmp_path / "initial.sqlite", seed=1, autostart=False)
    session = app.state.session
    session.system = replace(session.system, journal_cap=2)
    now = session.engine.clock.now
    ladder = Ladder(average_rub=100_000, step_pct=5, start_rub=95_000, ceiling_rub=140_000)
    cargo = Cargo(
        cargo_id="C-RATE",
        owner_company_id="Эксп1",
        visibility=("Эксп1",),
        shared=False,
        channel="private",
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        weight_t=20.0,
        body_type="tent",
        created_at=now,
        price_rub=float(ladder.start_rub),
        source="average_prices",
        vat_basis="without_vat",
        demo=True,
        ladder=ladder,
        state="searching",
    )
    session.sim.add_cargo(cargo)
    session.engine.clock.jump_to(now + timedelta(hours=3))
    session.sim._apply_ladder(cargo, 3, now=session.engine.clock.now)
    assert cargo.price_rub > ladder.start_rub
    session._capture()
    card = session.cargo(cargo.cargo_id)
    assert card["initial_price_rub"] == ladder.start_rub
    assert card["price_rub"] == cargo.price_rub
    assert "ladder" not in card
    prevs = [
        row["detail"]["previous_price_rub"]
        for row in card["events"]
        if row["type"] == "cargo" and "previous_price_rub" in row["detail"]
    ]
    assert prevs and min(prevs) > ladder.start_rub


@needs_node
def test_open_card_reloads_once_per_frame(tmp_path):
    result = _node(tmp_path, SNAPSHOT)
    assert result == {"both": 1, "journalOnly": 1, "dialogsOnly": 1, "same": 0}


def _message(seq: int, sender: str, recipient: str, kind: str, short: str, conversation: str = "c1") -> dict:
    return {
        "id": f"m{seq}",
        "sim_at": f"2026-11-04T10:0{seq}:00+03:00",
        "type": "message",
        "title": f"{sender} → {recipient}: {short}",
        "card_title": f"{sender} → {recipient}: {short}",
        "detail": {"kind": kind, "sender": sender, "recipient": recipient, "conversation_id": conversation, "round": 1},
    }


def test_card_merges_requests_with_replies():
    from tksim.web.feed import _merge_replies

    rows = [
        _message(0, "Эксп1", "ТК1", "ask_price", "Запрос цены.", "c1"),
        _message(1, "Эксп1", "ТК2", "ask_price", "Запрос цены.", "c2"),
        _message(2, "Эксп1", "ТК3", "ask_price", "Запрос цены.", "c3"),
        _message(3, "ТК1", "Эксп1", "quote", "Готов от 88 933 ₽.", "c1"),
        _message(4, "ТК2", "Эксп1", "decline", "Отказ: не успеть к погрузке.", "c2"),
        _message(5, "Эксп1", "ТК1", "offer", "Моя ставка 80 000 ₽.", "c1"),
        _message(6, "ТК1", "Эксп1", "decline", "Отказ: низкая ставка. Готов от 85 000 ₽.", "c1"),
        _message(7, "Эксп1", "ТК1", "offer", "Новая ставка 85 000 ₽ (было 80 000 ₽).", "c1"),
        _message(8, "ТК1", "Эксп1", "ready", "Готов, машина ТК1-1, подача 04.11 12:00.", "c1"),
    ]
    merged = _merge_replies(rows)
    assert [row["card_title"] for row in merged] == [
        "Эксп1 → ТК1: запрос цены — готов от 88 933 ₽",
        "Эксп1 → ТК2: запрос цены — отказ: не успеть к погрузке",
        "Эксп1 → ТК3: запрос цены — ждёт ответа",
        "Эксп1 → ТК1: моя ставка 80 000 ₽ — отказ: низкая ставка. Готов от 85 000 ₽",
        # «Готов» не склеивается: с него начинается сделка.
        "Эксп1 → ТК1: Новая ставка 85 000 ₽ (было 80 000 ₽).",
        "ТК1 → Эксп1: Готов, машина ТК1-1, подача 04.11 12:00.",
    ]
    first = merged[0]
    assert first["id"] == "m0" and first["sim_at"] == "2026-11-04T10:00:00+03:00"
    assert first["detail"]["reply"] == "Готов от 88 933 ₽."
    assert first["detail"]["reply_kind"] == "quote"
    assert first["detail"]["reply_at"] == "2026-11-04T10:03:00+03:00"
    assert first["reply_id"] == "m3"
    assert first["title"] == "Эксп1 → ТК1: Запрос цены. · ТК1 → Эксп1: Готов от 88 933 ₽."
    assert "reply" not in merged[2]["detail"]

    # Диалог ушёл дальше без ответа на запрос цены — «без ответа».
    silent = _merge_replies(
        [
            _message(0, "Эксп1", "ТК1", "ask_price", "Запрос цены.", "c1"),
            _message(1, "Эксп1", "ТК1", "offer", "Моя ставка 80 000 ₽.", "c1"),
        ]
    )
    assert silent[0]["card_title"] == "Эксп1 → ТК1: запрос цены — без ответа"
    assert silent[1]["card_title"] == "Эксп1 → ТК1: Моя ставка 80 000 ₽."

    # ТК успела спросить про этот же груз как плечо круга другого груза: ставка на запрос
    # приходит следом и склеивается с запросом, вопрос и ответ на него остаются своими строками.
    asked = _merge_replies(
        [
            _message(0, "Эксп1", "ТК1", "ask_price", "Запрос цены.", "c1"),
            _message(1, "ТК1", "Эксп1", "round_ask", "Ещё в силе? Какая ставка?", "c1"),
            _message(2, "ТК1", "Эксп1", "quote", "Готов от 78 162 ₽.", "c1"),
            _message(3, "Эксп1", "ТК1", "round_answer", "В силе, ставка 57 279 ₽.", "c1"),
        ]
    )
    assert [row["card_title"] for row in asked] == [
        "Эксп1 → ТК1: запрос цены — готов от 78 162 ₽",
        "ТК1 → Эксп1: Ещё в силе? Какая ставка?",
        "Эксп1 → ТК1: В силе, ставка 57 279 ₽.",
    ]


def test_card_api_merges_price_requests(tmp_path):
    app = create_app(db_path=tmp_path / "merge.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        session.tick(48)
        merged = 0
        for cargo_id in session.sim.cargos:
            card = client.get(f"/api/cargos/{cargo_id}").json()
            messages = [row for row in card["events"] if row["type"] == "message"]
            # Отдельной строки ответа на запрос цены не остаётся: ставка ТК в журнале карточки только внутри запроса.
            assert not [row for row in messages if row["detail"]["kind"] == "quote"]
            for row in messages:
                if row["detail"]["kind"] == "ask_price" and row["detail"].get("reply_kind"):
                    merged += 1
                    assert " — " in row["card_title"]
        assert merged > 0
