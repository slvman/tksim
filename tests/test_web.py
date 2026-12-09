"""API дашборда и дневное окно движения для интерполяции на карте."""

import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.labels import label
from tksim.rates.snapshot import open_default_provider
from tksim.sim.runner import _money
from tksim.web.__main__ import dashboard_db
from tksim.web.app import create_app
from tksim.web.feed import cargo_card

START = "2026-11-02T08:00:00+03:00"

MSK = timezone(timedelta(hours=3))


def _force_rates_dir(monkeypatch, directory: Path) -> None:
    """Источник ставок из каталога теста, не из содержимого репо data/."""
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "tksim.web.session.open_default_provider",
        lambda: open_default_provider(directory),
    )


def test_second_launch_starts_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    first = create_app(db_path=dashboard_db(4), seed=4, autostart=False)
    with TestClient(first) as client:
        client.app.state.session.tick(10)
        moved = client.get("/api/state").json()["clock"]["sim_now"]
    assert moved != START
    second = create_app(db_path=dashboard_db(4), seed=4, autostart=False)
    with TestClient(second) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/state").json()["clock"]["sim_now"] == START


def test_state_lists_world(tmp_path, monkeypatch):
    # Пустой каталог → демо-ставки; не зависит от data/average_prices_*.json в репо.
    _force_rates_dir(monkeypatch, tmp_path / "empty-rates")
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"ok": True}
        page = client.get("/")
        assert page.status_code == 200
        assert 'id="map"' in page.text
        state = client.get("/api/state").json()
        assert state["bus_mode"] == "local"
        assert state["rates"] == "demo"
        assert state["rates_label"] == "демо-ставки"
        assert state["rates_captured_on"] is None
        assert 'id="bus-label"' in page.text
        assert "rates_label" in client.get("/static/app.js").text
        assert state["clock"]["accel"] == 60
        assert len(state["cities"]) == 9
        assert {city["code"] for city in state["cities"]} == {
            "msk",
            "nnov",
            "kzn",
            "sam",
            "vrn",
            "rnd",
            "krd",
            "vlg",
            "yar",
        }
        assert "spb" not in {city["code"] for city in state["cities"]}
        assert len(state["companies"]) == 6
        assert len(state["trucks"]) == 15
        assert sum(company["counts"]["trucks"] for company in state["companies"]) == 15
        for row in state["companies"]:
            assert row["counts"]["open_cargos"] >= 0 and row["counts"]["active_trips"] >= 0
            assert row["counts"]["cargos"] == row["counts"]["cargos_individual"] + row["counts"]["cargos_lots"]
        open_ids = {
            cargo["id"] for cargo in state["cargos"] if cargo["state"] in {"new", "searching"}
        }
        for row in state["companies"]:
            seen = {c["id"] for c in state["cargos"] if row["id"] in c["visibility"]} & open_ids
            assert row["counts"]["open_cargos"] <= len(seen)
        assert all("earned_rub" in row and "dialogs_in" in row and "dialogs_out" in row for row in state["companies"])
        assert all(row["dialogs_in"] == 0 and row["dialogs_out"] == 0 for row in state["companies"])
        assert "data-map-mode" not in page.text
        assert "data-company-mode" not in page.text
        assert "Компактно" not in page.text and "Подробно" not in page.text
        assert 'id="map-details"' not in page.text
        assert 'class="side-grid"' in page.text
        # На «Сейчас» нет списков рейсов и грузов; компании — отдельным блоком на всю ширину.
        assert 'id="panel-trips"' not in page.text
        assert 'id="panel-cargos"' not in page.text
        assert 'id="panel-companies"' in page.text
        assert 'id="panel-journal"' in page.text
        assert 'id="panel-dialogs"' in page.text
        assert 'id="view-log"' in page.text
        assert 'id="tab-log"' in page.text
        assert 'id="dialog-search"' in page.text
        assert 'id="dialog-status"' in page.text
        assert "panel-journal" in page.text.split('id="view-log"', 1)[1]
        assert "panel-dialogs" in page.text.split('id="view-log"', 1)[1]
        assert "panel-journal" not in page.text.split('id="view-map"', 1)[1].split('id="view-log"', 1)[0]
        assert 'id="companies"' in page.text
        js = client.get("/static/app.js").text
        assert "/company/" in js
        assert "dialogs_in" in js and "↓" in js
        # Тело карточки компании собирает stats.js (показатели по роли).
        cards_js = client.get("/static/stats.js").text
        assert "open_cargos" in cards_js and "active_trips" in cards_js and "is-zero" in cards_js
        assert "showPane" not in js
        assert 'log: "#view-log"' in js
        assert "visibleDialogs" in js
        # with_deal только при статусе «Сделка», не всегда.
        assert 'with_deal: "true"' not in js
        assert 'params.set("with_deal", "true")' in js
        assert '<option value="deal">Сделка</option>' in page.text
        for truck in state["trucks"]:
            assert "lat" not in truck
            for segment in truck["segments"]:
                assert "lat" not in segment


def test_visible_cargos_split_into_individual_and_lots(tmp_path, monkeypatch):
    """Живые грузы в видимости — индивидуальные плюс общие лоты, без отдельной выдуманной метрики."""
    _force_rates_dir(monkeypatch, tmp_path / "empty-rates")
    app = create_app(db_path=tmp_path / "split.sqlite", seed=4, autostart=False)
    done = {"delivered", "expired"}
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        session.tick(24)
        state = client.get("/api/state").json()
    saw_both = False
    for row in state["companies"]:
        visible = [
            cargo
            for cargo in state["cargos"]
            if row["id"] in cargo["visibility"] and cargo["state"] not in done
        ]
        individual = sum(1 for cargo in visible if not cargo["shared"])
        lots = sum(1 for cargo in visible if cargo["shared"])
        assert row["counts"]["cargos_individual"] == individual
        assert row["counts"]["cargos_lots"] == lots
        assert row["counts"]["cargos"] == individual + lots
        if individual and lots:
            saw_both = True
    assert saw_both


def test_state_with_average_prices_snapshot(tmp_path, monkeypatch):
    """Режим со снимком ATI: лишние направления (СПб) не ломают дашборд."""
    from tksim.rates.snapshot import SnapshotRateProvider, data_dir, latest_snapshot_path

    path = latest_snapshot_path(data_dir())
    if path is None:
        # Без файла в data/ — мини-снимок в tmp (как в test_rates_snapshot).
        import json

        doc = {
            "demo": False,
            "source": "average_prices",
            "vat_basis": "without_vat",
            "body_type": "tent",
            "tonnage_t": 20,
            "captured_on": "2026-11-01",
            "lanes": [
                {
                    "from_city_id": 3611,
                    "to_city_id": 80,
                    "average_rub_per_km": 50,
                    "upper_rub_per_km": 55,
                    "bottom_rub_per_km": 45,
                    "average_rub": 35500,
                    "distance_km": 710,
                },
                # «СПб» (ati id 1) — лишнее для 9 городов сценария.
                {
                    "from_city_id": 1,
                    "to_city_id": 3611,
                    "average_rub_per_km": 40,
                    "upper_rub_per_km": 44,
                    "bottom_rub_per_km": 36,
                    "average_rub": 28000,
                    "distance_km": 700,
                },
            ],
            "missing": [],
            "note": "test",
            "volume_m3": 82,
        }
        snap = tmp_path / "rates-snap"
        snap.mkdir()
        (snap / "average_prices_2026-11-01.json").write_text(json.dumps(doc), encoding="utf-8")
        _force_rates_dir(monkeypatch, snap)
    else:
        _force_rates_dir(monkeypatch, data_dir())
        assert isinstance(open_default_provider(data_dir()), SnapshotRateProvider)

    app = create_app(db_path=tmp_path / "snap.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        state = client.get("/api/state").json()
        assert state["rates"] == "average_prices"
        assert state["rates_captured_on"] == "2026-11-01"
        assert "снимок ATI" in state["rates_label"]
        assert "spb" not in {city["code"] for city in state["cities"]}
        client.app.state.session.tick(8)
        later = client.get("/api/state").json()
        assert later["clock"]["sim_now"] != START
        assert isinstance(later["cargos"], list)


def test_speed_presets_and_pause_freeze_clock(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        assert client.get("/api/state").json()["clock"]["presets"] == [60, 600, 1200, 2400, 3600]
        ok = client.post("/api/sim/speed", json={"accel": 1200})
        assert ok.status_code == 200
        assert ok.json()["accel"] == 1200
        assert client.post("/api/sim/speed", json={"accel": 2400}).json()["accel"] == 2400
        assert client.post("/api/sim/speed", json={"accel": 3600}).json()["accel"] == 3600
        for bad in (1, 300, 999):
            rejected = client.post("/api/sim/speed", json={"accel": bad})
            assert rejected.status_code == 422
        before = client.get("/api/state").json()["clock"]["sim_now"]
        assert client.post("/api/sim/pause").json()["paused"] is True
        client.app.state.session.tick(30)
        assert client.get("/api/state").json()["clock"]["sim_now"] == before
        assert client.post("/api/sim/resume").json()["paused"] is False
        client.app.state.session.tick(1)
        assert client.get("/api/state").json()["clock"]["sim_now"] != before
        clock_rows = client.get("/api/events", params={"type": "clock", "company": "ТК1"}).json()
        assert any(row["title"] == "Пауза" for row in clock_rows)


def test_fast_tick_fills_journal_and_sse_opens(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        events = client.get("/api/events", params={"type": "cargo", "limit": 50}).json()
        assert events
        assert events[0]["type"] == "cargo"
        state = client.get("/api/state").json()
        assert state["cargos"]
        with client.stream("GET", "/api/stream") as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            chunk = ""
            for piece in response.iter_text():
                chunk += piece
                if "\n\n" in chunk:
                    break
        assert "sim_now" in chunk
        assert chunk.startswith("data: ")


def test_dialogs_and_cargo_card(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        assert client.get("/api/dialogs/missing").status_code == 404
        assert client.get("/api/cargos/missing").status_code == 404
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        state = client.get("/api/state").json()
        assert isinstance(state["dialogs_seq"], int)
        assert state["dialogs_seq"] > 0
        dialogs = client.get("/api/dialogs").json()
        assert dialogs
        head = dialogs[0]
        assert head["forwarder_id"] and head["carrier_id"] and head["cargo_id"]
        assert head["status"] in {"открыт", "закрыт"}
        assert head["bus"] == "local"
        assert head["sim_at"]
        own = client.get("/api/dialogs", params={"company": head["carrier_id"]}).json()
        assert own and all(head["carrier_id"] in {row["forwarder_id"], row["carrier_id"]} for row in own)
        same_cargo = client.get("/api/dialogs", params={"cargo": head["cargo_id"]}).json()
        assert same_cargo and all(row["cargo_id"] == head["cargo_id"] for row in same_cargo)
        dealt = client.get("/api/dialogs", params={"with_deal": True}).json()
        assert all(row.get("has_deal") and row.get("deal_kind") == "carriage" for row in dealt)
        assert len(dealt) <= len(dialogs)
        pulse = client.get("/api/companies").json()
        # Окно ↓/↑ — последний час симуляции, не все диалоги длинного тика.
        sim = client.app.state.session.sim
        cutoff = sim.engine.clock.now - timedelta(hours=1)
        expected_in: dict[str, int] = {}
        expected_out: dict[str, int] = {}
        for conversation in sim.bus.conversations.values():
            messages = sim.bus.messages_in(conversation.conversation_id)
            started = messages[0].sim_at if messages else None
            if started is None or started < cutoff:
                continue
            expected_in[conversation.carrier_id] = expected_in.get(conversation.carrier_id, 0) + 1
            expected_out[conversation.forwarder_id] = expected_out.get(conversation.forwarder_id, 0) + 1
        for row in pulse:
            assert row["dialogs_in"] == expected_in.get(row["id"], 0)
            assert row["dialogs_out"] == expected_out.get(row["id"], 0)
        detail = client.get(f"/api/dialogs/{head['id']}").json()
        assert detail["messages"]
        message = detail["messages"][0]
        assert "ETK/1" not in message["text"]
        assert message["text"]
        assert message["envelope"]["type"]
        card = client.get(f"/api/cargos/{head['cargo_id']}").json()
        assert card["visibility"]
        assert "ladder" not in card
        assert any(row["id"] == head["id"] for row in card["dialogs"])
        assert card["events"]
        bumps = [
            row
            for row in client.get("/api/events", params={"type": "cargo", "limit": 500}).json()
            if "previous_price_rub" in row["detail"]
        ]
        assert bumps
        assert bumps[0]["detail"]["price_rub"] > bumps[0]["detail"]["previous_price_rub"]
        head = bumps[0]
        detail = head["detail"]
        assert "ставка" not in head["title"]
        scenario = client.app.state.session.engine.scenario
        assert head["title"] == (
            f"Груз {detail['cargo_id']} {scenario.city(detail['origin']).name} → {scenario.city(detail['dest']).name}: "
            f"{_money(detail['previous_price_rub'])} → {_money(detail['price_rub'])} ₽"
        )
        raised = client.get(f"/api/cargos/{bumps[0]['detail']['cargo_id']}").json()
        assert any("previous_price_rub" in event["detail"] for event in raised["events"])


def test_event_window_opens_cargo_card(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        events = client.get("/api/events", params={"limit": 500}).json()
        mentioned = [row for row in events if re.search(r"\bC-\d+", row["title"])]
        assert {row["type"] for row in mentioned} >= {"cargo", "offer"}
        for row in mentioned:
            assert row["detail"]["cargo_id"] == re.search(r"\bC-\d+", row["title"]).group()
        for row in events:
            cargo_id = row["detail"].get("cargo_id")
            if not cargo_id:
                continue
            response = client.get(f"/api/cargos/{cargo_id}")
            assert response.status_code == 200
            card = response.json()
            assert card["id"] == cargo_id
            if row["type"] != "offer":
                assert row["id"] in {event["id"] for event in card["events"]}
        for script in ("app.js", "company.js"):
            js = client.get(f"/static/{script}").text
            assert 'key === "cargo_id" && value' in js
            assert "replaceChildren(cargoLink(value))" in js
            assert "function cargoLink" in js and "openCargo(cargoId)" in js
            assert 'entityHref("cargo"' in js


def test_cargo_card_journal_skips_header_repeats(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        cargos = client.get("/api/state").json()["cargos"]
        seen = set()
        for cargo in cargos:
            card = client.get(f"/api/cargos/{cargo['id']}").json()
            for row in card["events"]:
                seen.add(row["type"])
                short = row["card_title"]
                assert cargo["id"] in row["title"] or row["type"] not in {"cargo", "offer", "profit"}
                assert cargo["id"] not in short
                assert "Груз" not in short
                assert client.app.state.session.sim._route(cargo["origin"], cargo["dest"]) not in short
                detail = row["detail"]
                if row["type"] == "cargo" and "previous_price_rub" in detail:
                    assert short == f"Ставка: {_money(detail['previous_price_rub'])} → {_money(detail['price_rub'])} ₽"
                elif row["type"] == "cargo":
                    assert short.split(". Прибыль: ")[0] == label(detail["state"]).capitalize()
                elif row["type"] == "message":
                    assert short.startswith(f"{detail['sender']} → {detail['recipient']}: ")
        assert {"cargo", "message"} <= seen and "offer" not in seen
        assert any(row["title"].startswith("Груз ") for row in client.get("/api/events").json())
        app_js = client.get("/static/app.js").text
        company_js = client.get("/static/company.js").text
        for js in (app_js, company_js):
            assert "${row.card_time} ${cityText(row.card_title || row.title)}" in js
        assert company_js.count("row.card_title") == 1
        assert app_js.count("row.card_title") == 1


def test_cargo_card_dedupes_consecutive_identical_truck_rows(tmp_path):
    """Двойной _capture() в одном тике не должен давать две одинаковые строки «в рейсе» подряд."""
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    app.state.session.tick(48)
    sim = app.state.session.sim
    cargo_id = next(iter(sim.cargos))
    truck_row = {
        "id": 999991,
        "sim_at": "2026-11-02T10:00:00+03:00",
        "type": "truck",
        "companies": ["ТК1"],
        "title": "ТК1-1 в рейсе: Москва → Самара, груз C-1234",
        "detail": {
            "truck_id": "ТК1-1",
            "state": "in_transit",
            "city": "msk",
            "cargo_id": cargo_id,
            "company_id": "ТК1",
            "origin": "msk",
            "dest": "sam",
        },
    }
    dup = {**truck_row, "id": 999992}
    card = cargo_card(sim, cargo_id, [truck_row, dup])
    assert card is not None
    same_title = [row for row in card["events"] if row["type"] == "truck" and row["title"] == truck_row["title"]]
    assert len(same_title) == 1


def test_cargo_card_journal_has_every_event(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        sim = session.sim
        session.set_speed(3600)
        delivered: list[str] = []
        expired: list[str] = []
        for _ in range(100):
            session.tick(5)
            delivered = [
                cargo_id
                for cargo_id, deal in sim.deals.items()
                if deal.kind == "carriage" and sim.cargos[cargo_id].state == "delivered"
            ]
            expired = [cargo.cargo_id for cargo in sim.cargos.values() if cargo.state == "expired"]
            if delivered and expired:
                break
        assert delivered and expired
        trips = 0
        for cargo_id in delivered + expired[:1]:
            cargo = sim.cargos[cargo_id]
            rows = client.get(f"/api/cargos/{cargo_id}").json()["events"]
            ids = [row["id"] for row in rows]
            moments = [datetime.fromisoformat(row["sim_at"]) for row in rows]
            assert moments == sorted(moments)
            logged = [
                row["id"]
                for row in session.journal
                if row["detail"].get("cargo_id") == cargo_id and row["type"] != "offer"
            ]
            assert set(logged) <= set(ids)
            conversations = {c.conversation_id for c in sim.bus.conversations.values() if c.cargo_id == cargo_id}
            sent = [m.message_id for m in sim.bus.messages.values() if m.conversation_id in conversations]
            # Ответ ТК на запрос склеен со строкой запроса: каждое сообщение учтено ровно один раз, по порядку шины.
            shown = []
            for row in rows:
                if row["type"] == "message":
                    shown.append(row["id"])
                    if row.get("reply_id"):
                        shown.append(row["reply_id"])
            assert sorted(shown, key=sent.index) == sent
            assert [row["id"] for row in rows if row["type"] == "message"] == [m for m in sent if m in ids]
            assert "offer" not in {row["type"] for row in rows}
            states = [row["detail"].get("state") for row in rows if row["type"] == "cargo"]
            assert "searching" in states
            assert states.index("searching") < ids.index(sent[0])
            for row in rows:
                assert cargo_id not in row["card_title"]
                assert sim._route(cargo.origin, cargo.dest) not in row["card_title"]
                assert "Груз" not in row["card_title"]
            if cargo_id in expired:
                assert rows[-1]["detail"].get("state") == "expired"
                assert rows[-1]["card_title"] == "Снят"
                continue
            kinds = {row["detail"]["kind"] for row in rows if row["type"] == "message"}
            classic = {"offer", "ready", "propose_deal", "deal_confirm", "scheduled"}
            # Сделку одним рейсом может предложить и сама ТК — после своего вопроса
            # «ещё в силе? какая ставка?»: «Готов» тогда тоже не говорится.
            asked = {"round_answer", "propose_deal", "deal_confirm", "scheduled"}
            # «Готов» есть у обычного закрытия. Круг по памяти его не говорит,
            # но предложение сделки и подтверждение перед «Рейс назначен» обязательны.
            # Ставку плеча экспедитор называет опросом или ответом на вопрос ТК «ещё в силе? какая ставка?».
            if sim.deals[cargo_id].pair_cargo_id:
                assert {"propose_deal", "deal_confirm", "scheduled"} <= kinds
                assert kinds & {"offer", "round_answer"}
            else:
                assert classic <= kinds or asked <= kinds
            deal = ids.index(next(row["id"] for row in rows if row["type"] == "deal"))
            assert deal > ids.index(next(row["id"] for row in rows if row["detail"].get("kind") == "scheduled"))
            trips += any(row["type"] == "truck" and row["detail"]["state"] == "in_transit" for row in rows)
            # Тик может перескочить стоянку погрузки: состояние loading в журнале может не появиться.
            assert {"in_transit", "delivered"} <= set(states)
            assert rows[[row["detail"].get("state") for row in rows].index("delivered")]["card_title"].startswith("Доставлен")
        # Рейс встык за предыдущим не меняет state машины, такой записи «в рейсе» нет в журнале и в карточке.
        assert trips
        app_js = client.get("/static/app.js").text
        assert "card.events.slice" not in app_js


def test_offer_event_opens_its_dialog(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        offers = client.get("/api/events", params={"type": "offer", "limit": 500}).json()
        assert offers
        grouped = [row for row in offers if row["title"].startswith("Отказы")]
        assert grouped and all(row["detail"]["declines"] and "conversation_id" not in row["detail"] for row in grouped)
        offers = [row for row in offers if row["detail"].get("conversation_id")]
        assert offers
        dealt = {row["id"] for row in client.get("/api/dialogs", params={"with_deal": True}).json()}
        without_deal = [row for row in offers if row["detail"]["conversation_id"] not in dealt]
        assert without_deal
        for row in offers:
            detail = row["detail"]
            response = client.get(f"/api/dialogs/{detail['conversation_id']}")
            assert response.status_code == 200
            head = response.json()["conversation"]
            assert (head["cargo_id"], head["forwarder_id"], head["carrier_id"]) == (
                detail["cargo_id"],
                detail["forwarder_id"],
                detail["carrier_id"],
            )
            assert response.json()["messages"]
        for page in ("/", "/company/Эксп1"):
            assert '<button type="button" id="event-thread" hidden>Диалог</button>' in client.get(page).text
        app_js = client.get("/static/app.js").text
        company_js = client.get("/static/company.js").text
        assert "threadButton.onclick = () => openThread(conversationId);" in app_js
        assert "threadBtn.onclick = () => conversationId && openThread(conversationId);" in company_js
        for js in (app_js, company_js):
            assert "const cargoSoon = throttle(() => openCargoId && cargoDialog.open && loadCargo(openCargoId));" in js
            assert "openCargoId && cargoDialog.open) cargoSoon(" in js
            assert "cargoDialog.open) openCargo(" not in js
            assert "cargoDialog.open && openCargo(" not in js
            start = js.index("function openEvent(")
            end = js.index("\nfunction ", start + 1)
            assert 'if (key === "conversation_id") continue;' in js[start:end]


def test_cargo_card_polls_collapsed(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        head = client.get("/api/dialogs").json()[0]
        card = client.get(f"/api/cargos/{head['cargo_id']}").json()
        assert len(card["dialogs"]) >= 1
        assert all(offer["conversation_id"] for offer in card["offers"])
        for name, caption in (("app.js", "Опросы: "), ("company.js", "опросы: ")):
            js = client.get(f"/static/{name}").text
            block = js[js.index("function pollsBlock(") : js.index("\n}\n", js.index("function pollsBlock("))]
            assert 'createElement("details")' in block
            assert "block.open = open;" in block
            assert f"`{caption}${{card.dialogs.length}}`" in block
            assert "pollsBlock(card, pollsOpen)" in js
            assert "cargoDialog.open && String(openCargoId) === want" in js
            assert "Предложения: ${card.offers" not in js
        css = client.get("/static/app.css").text
        assert ".cargo-polls summary" in css


def test_company_page_and_api(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        assert client.get("/company/missing").status_code == 404
        assert client.get("/api/companies/missing").status_code == 404
        page = client.get("/company/ТК2")
        assert page.status_code == 200
        assert "company.js" in page.text
        assert "company.css" in page.text
        listing = client.get("/api/companies").json()
        assert len(listing) == 6
        assert all(
            "earned_rub" in row and "expected_rub" in row and "dialogs_in" in row and "dialogs_out" in row
            for row in listing
        )
        morning = client.get("/api/companies/ТК2").json()
        assert morning["company"]["earned_rub"] == 0
        assert morning["money"]["history"] == []
        client.app.state.session.engine.advance_to(datetime.fromisoformat("2026-11-02T18:00:00+03:00"))
        detail = client.get("/api/companies/ТК2").json()
        assert detail["company"]["id"] == "ТК2"
        assert detail["company"]["home"] == "vlg"
        assert detail["home_name"] == "Волгоград"
        assert detail["company"]["earned_rub"] == -20_000
        assert detail["company"]["fixed_cost_rub_per_month"] == 600_000
        assert detail["money"]["earned_rub"] == -20_000
        assert detail["money"]["expected_rub"] == 0
        assert detail["money"]["fixed_cost_rub_per_month"] == 600_000
        assert detail["money"]["total_rub"] == -20_000
        assert len(detail["money"]["history"]) == 1
        assert detail["money"]["history"][0]["profit_rub"] == -20_000
        assert detail["money"]["history"][0]["cost_kind"] == "fixed_day"
        assert detail["money"]["history"][0]["title"] == "фиксированные расходы, 02.11.2026"
        assert len(detail["trucks"]) == detail["company"]["counts"]["trucks"]
        codes = {city.sim_code for city in client.app.state.session.engine.scenario.cities}
        assert all(truck["city"] in codes for truck in detail["trucks"])
        assert "events" not in detail and "dialogs" not in detail and "offers" in detail
        assert "Диалоги со сделкой" not in page.text and "Рейсы и сделки" in page.text
        assert "Грузы и предложения" in page.text
        assert "id=\"journal\"" not in page.text
        assert "Дневные параметры" not in page.text
        assert 'href="/model"' in page.text
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        later = client.get("/api/companies/Эксп1").json()
        assert later["company"]["id"] == "Эксп1"
        assert later["company"]["counts"]["trucks"] == 0
        assert isinstance(later["cargos"], list)
        assert "events" not in later
        assert "earned_rub" in later["company"]
        assert "money" in later
        # У сделки перевозки есть ссылка на её диалог; свой парк диалога не ведёт.
        dialog_ids = {row["id"] for row in client.get("/api/dialogs").json()}
        for row in later["deals"]:
            assert row["origin"] and row["dest"]
            if row["kind"] == "carriage":
                assert row["dialog_id"] in dialog_ids
            else:
                assert row["dialog_id"] is None
        assert 'id="company-stats"' in page.text
        # Плитки статистики: экспедитор без парка и без порожнего пробега, деньги — по его строкам сделок.
        stats = later["stats"]
        assert stats["fleet"] is None and stats["km"]["empty"] == 0
        assert stats["trips"]["total"] == stats["trips"]["active"] + stats["trips"]["completed"] > 0
        assert stats["km"]["total"] == stats["km"]["loaded"] > 0
        assert stats["money"]["profit_rub"] == stats["money"]["revenue_rub"] - stats["money"]["cost_rub"]
        assert stats["money"]["earned_rub"] == later["company"]["earned_rub"]
        assert len(stats["money"]["cum_rub"]) == len(stats["money"]["days"])
        assert stats["money"]["cum_rub"][-1] == later["company"]["earned_rub"]
        assert stats["cargos"]["total"] == sum(stats["cargos"][key] for key in ("delivered", "expired", "live"))
        carrier = client.get("/api/companies/ТК2").json()["stats"]
        freight = client.get("/api/state").json()["freight"]["trips"]
        row = next(item for item in freight["carriers"] if item["id"] == "ТК2")
        assert carrier["trips"]["total"] == row["active"] + row["completed"]
        assert (carrier["km"]["loaded"], carrier["km"]["empty"]) == (row["loaded_km"], row["empty_km"])
        assert carrier["money"]["revenue_rub"] == row["revenue_rub"]
        assert carrier["fleet"]["trucks"] == len(detail["trucks"])


def test_company_card_rows_wrap_instead_of_clipping(tmp_path):
    """Строка карточки компании читается целиком: перенос, без обрезки по краю."""
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        page = client.get("/company/ТК1")
        assert page.status_code == 200
        assert "/static/company.css?v=m3" in page.text
        css = client.get("/static/company.css").text
        start = css.index(".company-page #trip-list .linkish")
        block = css[start : css.index("}", start) + 1]
        assert "white-space: normal" in block
        assert "overflow-wrap: anywhere" in block
        assert "overflow: visible" in block
        assert "text-overflow: ellipsis" not in block
        assert "white-space: nowrap" not in block
        assert "min-width: 0" in css
        # Дашборд по-прежнему одна строка с многоточием; страница компании это перекрывает.
        dashboard = client.get("/static/app.css").text
        dash = dashboard[dashboard.index("#trip-list .linkish") : dashboard.index("#trip-list .linkish") + 280]
        assert "text-overflow: ellipsis" in dash
        assert "white-space: nowrap" in dash
        # Списки страницы короткие: не больше 200 строк.
        assert "slice(0, 200)" in client.get("/static/company.js").text


def _open_cargo(session, cargo_id: str):
    from tksim.cargo.ladder import Ladder
    from tksim.cargo.model import Cargo

    cargo = Cargo(
        cargo_id=cargo_id,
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
        created_at=session.engine.clock.now,
        price_rub=10_000.0,
        source="average_prices",
        vat_basis="without_vat",
        demo=True,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_000, ceiling_rub=14_000),
        state="searching",
    )
    session.sim.cargos[cargo_id] = cargo
    return cargo


def test_company_api_shows_only_live_offers_and_caps_them(tmp_path):
    """Список держит запрос, пока экспедитор не ответил «уже не предлагаю». Отказ и сделка не входят."""
    from tksim.sim.runner import Offer
    from tksim.web.company import COMPANY_OFFERS_LIMIT

    app = create_app(db_path=tmp_path / "offers-cap.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        assert "slice(0, 200)" in client.get("/static/company.js").text
        session = client.app.state.session
        cargo = _open_cargo(session, "C-OPEN")
        for index in range(COMPANY_OFFERS_LIMIT + 25):
            offer = Offer(
                offer_id=f"O-C-OVERFLOW-{index:04d}",
                cargo_id=cargo.cargo_id,
                forwarder_id="Эксп1",
                carrier_id="ТК2",
                round=1,
                rate_rub=100_000.0,
                state="declined",
                reason="low_rate",
            )
            session.sim.offers[offer.offer_id] = offer
        assert client.get("/api/companies/ТК2").json()["offers"] == []
        session.sim.offers["O-C-OVERFLOW-0000"].state = "confirmed"
        assert client.get("/api/companies/ТК2").json()["offers"] == []
        # Снятие запроса груз не снимает: ТК ещё может строить по нему рейс.
        held = session.sim.offers["O-C-OVERFLOW-0001"]
        held.state = "released"
        held.ask_price = True
        held.rate_rub = 0.0
        held.counter_rate_rub = 57_000
        listed = client.get("/api/companies/ТК2").json()["offers"]
        assert [row["id"] for row in listed] == ["O-C-OVERFLOW-0001"]
        assert listed[0]["state_label"] == "ставка ТК"
        # Груз закрыт в мире, но экспедитор «уже не предлагаю» не говорил.
        cargo.state = "expired"
        assert [row["id"] for row in client.get("/api/companies/ТК2").json()["offers"]] == ["O-C-OVERFLOW-0001"]
        # Прошлый раунд той же пары: вопрос уйдёт в новый id, а снять должен и старый.
        previous = session.sim.offers["O-C-OVERFLOW-0002"]
        previous.state = "released"
        previous.round = 1
        previous.ask_price = True
        held.round = 2
        assert [row["id"] for row in client.get("/api/companies/ТК2").json()["offers"]] == [
            "O-C-OVERFLOW-0002",
            "O-C-OVERFLOW-0001",
        ]
        conversation = session.sim.bus.start(
            forwarder_id="Эксп1",
            carrier_id="ТК2",
            cargo_id=cargo.cargo_id,
            title="C-OPEN",
        )
        assert conversation is not None
        session.sim._post_message(
            conversation_id=conversation.conversation_id,
            sender="Эксп1",
            recipient="ТК2",
            text="Нет, груз C-OPEN уже не предлагаю.",
            envelope={
                "type": "round_answer",
                "offer_id": held.offer_id,
                "cargo_id": cargo.cargo_id,
                "valid": False,
            },
        )
        assert client.get("/api/companies/ТК2").json()["offers"] == []
        # Раунд новее ответа экспедитор уже снова предложил: старое «нет» его не прячет.
        later = session.sim.offers["O-C-OVERFLOW-0004"]
        later.state = "released"
        later.round = 3
        later.ask_price = True
        assert [row["id"] for row in client.get("/api/companies/ТК2").json()["offers"]] == ["O-C-OVERFLOW-0004"]
        later.state = "declined"
        previous.state = "declined"
        held.round = 1
        session.sim._post_message(
            conversation_id=conversation.conversation_id,
            sender="Эксп1",
            recipient="ТК2",
            text="Да, груз C-OPEN в силе, ставка 50 000 ₽.",
            envelope={
                "type": "round_answer",
                "offer_id": held.offer_id,
                "cargo_id": cargo.cargo_id,
                "valid": True,
                "rate_rub": 50_000,
            },
        )
        assert [row["id"] for row in client.get("/api/companies/ТК2").json()["offers"]] == ["O-C-OVERFLOW-0001"]
        # «В силе» по снятому опросу со ставкой ставит declined. Это не отказ ТК, строка остаётся.
        held.state = "declined"
        held.ask_price = False
        held.reason = None
        held.rate_rub = 50_000
        affirmed = client.get("/api/companies/ТК2").json()["offers"]
        assert [row["id"] for row in affirmed] == ["O-C-OVERFLOW-0001"]
        assert affirmed[0]["state_label"] == "в силе"
        held.reason = "low_rate"
        assert client.get("/api/companies/ТК2").json()["offers"] == []
        held.reason = None
        held.state = "released"
        held.ask_price = True
        held.rate_rub = 0.0
        cargo.state = "searching"
        session.sim.offers["O-C-OVERFLOW-0003"].state = "ready"
        live = client.get("/api/companies/ТК2").json()["offers"]
        assert [row["id"] for row in live] == ["O-C-OVERFLOW-0003", "O-C-OVERFLOW-0001"]
        row = live[0]
        assert (row["origin"], row["dest"], row["weight_t"], row["volume_m3"]) == ("msk", "kzn", 20.0, 82)
        assert row["rate_rub"] == 100_000.0 and row["forwarder_id"] == "Эксп1"
        assert row["updated_at"] == cargo.created_at.isoformat()
        held.state = "declined"
        for offer in session.sim.offers.values():
            offer.state = "sent"
        capped = client.get("/api/companies/ТК2").json()
        assert len(capped["offers"]) == COMPANY_OFFERS_LIMIT
        assert capped["offers"][0]["id"] == f"O-C-OVERFLOW-{COMPANY_OFFERS_LIMIT + 24:04d}"
        js = client.get("/static/company.js").text
        assert "/api/stream?lite=1" in js
        assert "paintList(" in js
        assert client.get("/static/company.js").headers["cache-control"] == "no-cache"
        page = client.get("/company/ТК2")
        assert page.headers["cache-control"] == "no-cache"
        assert ".panel[hidden]" in client.get("/static/company.css").text


def test_company_page_caps_cargos_deals_and_history(tmp_path):
    from tksim.cargo.ladder import Ladder
    from tksim.cargo.model import Cargo
    from tksim.ledger import LedgerEntry
    from tksim.sim.types import Deal
    from tksim.web.company import COMPANY_OFFERS_LIMIT

    app = create_app(db_path=tmp_path / "lists-cap.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        now = session.engine.clock.now
        live_id = f"C-LIVE-{COMPANY_OFFERS_LIMIT + 5:04d}"
        for index in range(COMPANY_OFFERS_LIMIT + 30):
            cargo_id = live_id if index == COMPANY_OFFERS_LIMIT + 5 else f"C-OLD-{index:04d}"
            state = "assigned" if cargo_id == live_id else "delivered"
            session.sim.cargos[cargo_id] = Cargo(
                cargo_id=cargo_id,
                owner_company_id="Эксп1",
                visibility=("Эксп1", "ТК2"),
                shared=True,
                channel="private",
                origin="msk",
                dest="kzn",
                origin_city_id=3611,
                dest_city_id=80,
                weight_t=20.0,
                body_type="tent",
                created_at=now,
                price_rub=10_000.0,
                source="average_prices",
                vat_basis="without_vat",
                demo=True,
                ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_000, ceiling_rub=14_000),
                state=state,
            )
            deal_id = f"D-OVERFLOW-{index:04d}"
            session.sim.deals[deal_id] = Deal(
                deal_id=deal_id,
                cargo_id=cargo_id,
                kind="carriage",
                customer_id="Эксп1",
                carrier_id="ТК2",
                truck_id="ТК2-1",
                offer_id=None,
                customer_price_rub=10_000,
                carrier_rate_rub=8_000,
                vat_basis="without_vat",
                created_at=now,
            )
            session.sim.ledger.append(
                LedgerEntry(
                    entry_id=f"L-{index:04d}",
                    company_id="ТК2",
                    deal_id=deal_id,
                    cargo_id=cargo_id,
                    role="carrier",
                    revenue_rub=8_000,
                    cost_rub=7_000,
                    profit_rub=1_000,
                    cost_kind="run_cost",
                    recognized=True,
                    sim_at=now + timedelta(minutes=index),
                )
            )
        detail = client.get("/api/companies/ТК2").json()
        assert len(detail["cargos"]) == COMPANY_OFFERS_LIMIT
        assert detail["cargos"][0]["id"] == live_id
        assert all(row["state"] != "delivered" or row["id"] == live_id for row in detail["cargos"][:1])
        assert len(detail["deals"]) == COMPANY_OFFERS_LIMIT
        assert detail["deals"][0]["id"] == f"D-OVERFLOW-{COMPANY_OFFERS_LIMIT + 29:04d}"
        assert len(detail["money"]["history"]) == COMPANY_OFFERS_LIMIT
        assert detail["money"]["history"][-1]["cargo_id"] == f"C-OLD-{COMPANY_OFFERS_LIMIT + 29:04d}"
        with client.stream("GET", "/api/stream", params={"lite": 1}) as response:
            assert response.status_code == 200
            chunk = ""
            for piece in response.iter_text():
                chunk += piece
                if "\n\n" in chunk:
                    break
        assert '"lite": true' in chunk
        assert "companies" not in chunk
        assert "offers" not in chunk


def test_step_advances_to_next_event_and_pauses(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        before = client.get("/api/state").json()["clock"]["sim_now"]
        assert before == START
        payload = client.post("/api/sim/step").json()
        assert payload["clock"]["paused"] is True
        assert payload["clock"]["sim_now"] != before
        after = client.get("/api/state").json()["clock"]["sim_now"]
        assert after == payload["clock"]["sim_now"]
        again = client.post("/api/sim/step").json()
        assert again["clock"]["sim_now"] != after
        assert again["clock"]["paused"] is True


def test_reset_restarts_like_fresh_process(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        moved = client.get("/api/state").json()
        assert moved["clock"]["sim_now"] != START
        assert moved["cargos"]
        page = client.get("/")
        assert 'id="step"' in page.text
        assert 'id="reset"' in page.text
        js = client.get("/static/app.js").text
        assert "citiesFrame" in js
        assert "applyMapLimits" in js
        assert "setMaxBounds" in js
        assert "sizeMapForCities" in js
        assert "fitCities" in js
        assert "geoAspect" in js
        assert "ResizeObserver" in js
        assert "invalidateSize" in js
        assert "minZoom: 4" in js
        assert "zoomSnap: 0" in js
        assert "zoomDelta: 0.25" in js
        assert "zoomControl: false" in js
        assert "paddingTopLeft" in js
        assert "paddingBottomRight" in js
        assert "/api/sim/step" in js
        assert "/api/sim/reset" in js
        assert "visibleDialogs" in js
        assert "Все компании" in page.text
        css = client.get("/static/app.css").text
        assert "border-radius: 0" in css
        assert ".card-earned" in css
        assert "is-neg" in css
        assert ".side-grid" in css
        assert ".log-board" in css
        assert ".dialog-pulse" in css
        assert "aspect-ratio" in css
        assert "grid-template-columns: auto minmax(420px, 1fr)" in css
        assert "leaflet-control-attribution" in css
        assert "background: var(--ink)" in css
        assert "companiesBlockHeight" not in js
        assert ".companies-panel" in css
        companies_panel = css[css.index(".companies-panel {") : css.index(".companies-panel {") + 120]
        assert "grid-column: 1 / -1" in companies_panel
        # Две строки компаний без скролла: overflow hidden, не auto.
        companies_css = css[css.index("#companies {") : css.index("#companies {") + 280]
        assert "flex-direction: column" in companies_css
        assert "overflow: hidden" in companies_css
        assert "overflow: auto" not in companies_css
        row_css = css[css.index(".company-row {") : css.index(".company-row {") + 220]
        assert "auto-fit" in row_css
        assert "360px" in row_css
        js = client.get("/static/app.js").text
        cards_js = client.get("/static/stats.js").text
        assert "card-earned" in cards_js
        assert "is-neg" in cards_js
        assert "заработано ${money" not in js
        assert "заработано ${" not in js
        # Списков «Рейсы» и «Грузы» на «Сейчас» больше нет.
        assert "function renderTrips()" not in js and "function renderCargos()" not in js
        assert "label(trip.status)" not in js
        assert "погрузка ${windowText}" not in js
        assert "label(cargo.state)" not in js
        company_js = client.get("/static/company.js").text
        assert "label(trip.status)" not in company_js
        assert "when(trip.arrive_at)" not in company_js
        assert "label(cargo.state)" not in company_js
        assert "cargo-row" in company_js
        assert "trip-to_pickup" in css or "trip-delivered" in css
        reset = client.post("/api/sim/reset").json()
        assert reset["clock"]["sim_now"] == START
        assert reset["clock"]["paused"] is False
        assert reset["clock"]["accel"] == 60
        assert reset["cargos"] == []
        assert reset["journal_seq"] >= 1
        assert all(row["dialogs_in"] == 0 and row["dialogs_out"] == 0 for row in reset["companies"])
        events = client.get("/api/events", params={"type": "clock"}).json()
        assert any(row["title"] == "Сброс прогона" for row in events)


def test_journal_shows_trip_from_engine_without_a2a_notices(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        carriage = set()
        for _ in range(4800):
            session.tick(1)
            carriage = {
                deal.cargo_id
                for deal in session.sim.deals.values()
                if deal.kind == "carriage" and session.sim.cargos[deal.cargo_id].state == "delivered"
            }
            if carriage:
                break
        assert carriage
        rows = client.get("/api/events", params={"limit": 2000}).json()
        assert not any(row["type"] == "status" for row in rows)
        assert not any(row["title"].startswith("A2A") for row in rows)
        cargo_id = min(carriage)
        states = {row["detail"].get("state") for row in rows if row["type"] == "cargo" and row["detail"].get("cargo_id") == cargo_id}
        assert "delivered" in states
        assert any(
            row["detail"].get("state") == "delivered" and row["detail"].get("cargo_id") == cargo_id and ". Прибыль: " in row["title"]
            for row in rows
        )
        assert all(dialog["last_type"] != "status" for dialog in client.get("/api/dialogs").json())
        html = client.get("/").text + client.get(f"/company/{session.sim.deals[cargo_id].carrier_id}").text
        assert 'value="status"' not in html


def test_journal_keeps_one_offer_row_per_dialog(tmp_path):
    from tksim.sim.runner import Offer

    app = create_app(db_path=tmp_path / "offers.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        session.tick(48)
        for rate in (100_000, 110_000, 120_000):
            offer = Offer(
                offer_id=f"O-C-9999-{rate // 1000}",
                cargo_id="C-9999",
                forwarder_id="Эксп2",
                carrier_id="ТК1",
                round=3,
                rate_rub=float(rate),
                state="sent",
            )
            session.sim.offers[offer.offer_id] = offer
            session._capture()
            if rate == 100_000:
                placed = next(row for row in session.journal if row["detail"].get("cargo_id") == "C-9999")
                place = session.journal.index(placed)
            offer.state = "declined"
            offer.reason = "low_rate"
            session._capture()
        rows = client.get("/api/events", params={"type": "offer", "limit": 500}).json()
        live = [row for row in rows if not row["title"].startswith("Отказы")]
        dialogs = [
            (row["detail"]["forwarder_id"], row["detail"]["carrier_id"], row["detail"]["cargo_id"]) for row in live
        ]
        assert len(dialogs) == len(set(dialogs))
        groups = [row for row in rows if row["title"].startswith("Отказы")]
        keys = [(row["detail"]["forwarder_id"], row["detail"]["cargo_id"], row["detail"]["round"]) for row in groups]
        assert keys and len(keys) == len(set(keys))
        mine = [row for row in rows if row["detail"]["cargo_id"] == "C-9999"]
        assert len(mine) == 1
        assert mine[0]["id"] == placed["id"]
        assert session.journal.index(mine[0]) == place
        assert mine[0]["title"] == "Отказы Эксп2 · C-9999 · раунд 3: ТК1 (низкая ставка)"
        assert mine[0]["detail"]["declines"] == [{"carrier_id": "ТК1", "reason": "low_rate"}]
        client.post("/api/sim/reset")
        assert client.get("/api/events", params={"type": "offer"}).json() == []


def _close_boards(sim) -> None:
    for carrier_id in list(sim.boards):
        sim._close_board(carrier_id)


def test_search_row_precedes_offers_in_journal_and_cargo_card(tmp_path):
    from test_phase1_sim import _cargo

    app = create_app(db_path=tmp_path / "search.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        sim = session.sim
        sim._targets = lambda forwarder_id, cargo: ["ТК1"]

        def finish(cargo_id: str, *, capture_each: bool) -> None:
            sim.add_cargo(_cargo(sim.engine.clock.now, cargo_id=cargo_id, price_rub=150_000.0))
            if capture_each:
                session._capture()
            for step in (sim._forwarders, sim._carriers, sim._forwarders, sim._carriers):
                step()
                if capture_each:
                    session._capture()
            _close_boards(sim)
            if capture_each:
                session._capture()
            for step in (sim._forwarders, sim._carriers, sim._forwarders):
                step()
                if capture_each:
                    session._capture()

        # C-STEP: захват после каждого шага, строка диалога переписывается при том же sim-time.
        # C-ONCE: поиск, предложения и сделка между двумя захватами.
        finish("C-STEP", capture_each=True)
        finish("C-ONCE", capture_each=False)
        session._capture()
        journal = list(reversed(client.get("/api/events", params={"limit": 500}).json()))
        for cargo_id in ("C-STEP", "C-ONCE"):
            assert sim.cargos[cargo_id].state == "assigned"
            for kind, rows in (
                ("offer", [row for row in journal if row["detail"].get("cargo_id") == cargo_id]),
                ("message", client.get(f"/api/cargos/{cargo_id}").json()["events"]),
            ):
                search = [i for i, row in enumerate(rows) if row["type"] == "cargo" and row["detail"].get("state") == "searching"]
                offers = [i for i, row in enumerate(rows) if row["type"] == kind]
                assert len(search) == 1 and offers
                assert search[0] < min(offers)
                logged = [row["id"] for row in rows if row["type"] != "message"]
                assert logged == sorted(logged)
                assert len({row["sim_at"] for row in rows}) == 1


@pytest.mark.usefixtures("wait_cost_off")
def test_booking_states_in_company_counts_journal_and_cargo_card(tmp_path):
    from test_phase1_sim import _cargo
    from tksim.sim.runner import _money, _when

    app = create_app(db_path=tmp_path / "booking.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        sim = session.sim
        sim._targets = lambda forwarder_id, cargo: ["ТК1"]

        def counts(company_id):
            row = next(r for r in client.get("/api/state").json()["companies"] if r["id"] == company_id)
            return row["counts"]["open_cargos"], row["counts"]["active_trips"]

        def offer_rows():
            rows = client.get("/api/events", params={"type": "offer", "limit": 500}).json()
            return [row for row in rows if row["detail"]["cargo_id"] == "C-WEB"]

        base_open, base_trips = counts("Эксп1")
        carrier_trips = counts("ТК1")[1]
        sim.add_cargo(_cargo(sim.engine.clock.now, cargo_id="C-WEB", price_rub=150_000.0))
        sim._forwarders()
        sim._carriers()
        sim._forwarders()
        sim._carriers()
        _close_boards(sim)
        session._capture()
        titles = [offer_rows()[0]["title"]]
        assert titles[-1].endswith(": готов")
        assert counts("Эксп1") == (base_open + 1, base_trips)
        card = client.get("/api/cargos/C-WEB").json()
        assert [row["carrier_id"] for row in card["ready"]] == ["ТК1"]
        assert card["ready"][0]["truck_id"] and card["deal"] is None
        assert "holds" not in card
        for step in (sim._forwarders, sim._carriers, sim._forwarders):
            step()
            session._capture()
            rows = offer_rows()
            assert len(rows) == 1
            titles.append(rows[0]["title"])
        ask = next(m for m in sim.bus.messages.values() if m.envelope and m.envelope.get("type") == "ask_price" and m.envelope["cargo_id"] == "C-WEB")
        sent = next(m for m in sim.bus.messages.values() if m.envelope and m.envelope.get("type") == "offer" and m.envelope["cargo_id"] == "C-WEB")
        prefix = (
            f"Предложение Эксп1 → ТК1 · C-WEB · раунд {sent.envelope['round']} · {_money(sent.envelope['rate_rub'])} ₽"
            f" (с {_when(ask.sim_at.isoformat())}): "
        )
        assert titles == [prefix + "готов", prefix + "предложение сделки", prefix + "подтверждение перевозки", prefix + "подтверждено"]
        assert counts("Эксп1") == (base_open, base_trips + 1)
        assert counts("ТК1")[1] == carrier_trips + 1
        card = client.get("/api/cargos/C-WEB").json()
        assert card["ready"] == [] and card["deal"]["carrier_id"] == "ТК1"
        dialog = next(row for row in client.get("/api/dialogs", params={"cargo": "C-WEB"}).json())
        assert dialog["last_type"] == "scheduled"
        messages = client.get(f"/api/dialogs/{dialog['id']}").json()["messages"]
        texts = [m["text"] for m in messages]
        assert texts[0].startswith("Груз C-WEB ") and "Какая ставка" in texts[0]
        assert "моя ставка" in texts[0]
        assert "погрузка до " in texts[0]
        assert all("card_date" in row and "card_time" in row for row in messages)
        assert messages[0]["card_time"] and len(messages[0]["card_time"]) == 5
        assert texts[1].startswith("Готов от ")
        assert texts[2].startswith("Моя ставка ")
        assert texts[3].startswith("Готов, машина ТК1-")
        deal_rate = f"{_money(card['deal']['rate_rub'])} ₽"
        proposal = (
            "Предлагаю заключить сделку."
            if any(deal_rate in text for text in texts[:4])
            else f"Предлагаю заключить сделку по ставке {deal_rate}."
        )
        assert texts[4:] == [
            proposal,
            "Подтверждаю перевозку.",
            f"Рейс назначен, сделка {card['deal']['id']}.",
        ]


def test_map_city_counts_and_moving_trucks_only(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        session.tick(24)
        state = client.get("/api/state").json()
        sim = session.sim
        by_city = state["open_cargos_by_city"]
        cities = {city["code"] for city in state["cities"]}
        assert set(by_city) <= cities
        for code in cities:
            expected = [
                cargo
                for cargo in sim.cargos.values()
                if cargo.origin == code
                and cargo.state in {"new", "searching"}
                and cargo.cargo_id not in sim.deals
            ]
            assert sum(by_city.get(code, {}).values()) == len(expected)
            owners = {cargo.owner_company_id or "shared" for cargo in expected}
            assert set(by_city.get(code, {})) == owners
        assert sum(sum(row.values()) for row in by_city.values()) > 0
        free = {}
        for truck in sim.engine.trucks.values():
            if truck.state == "free" and truck.parked:
                free.setdefault(truck.city, {}).setdefault(truck.company_id, 0)
                free[truck.city][truck.company_id] += 1
        assert state["free_by_city"] == free
        js = client.get("/static/app.js").text
        assert "open_cargos_by_city" in js and "openCargoCount(city.code)" in js
        assert "${part(openCargoCount(city.code))}<i>/</i>${part(freeCount(city.code))}" in js
        assert 'class="is-zero"' in js and "bindTooltip(cityTip(city)" in js
        assert "interactive: false" not in js
        place = js[js.index("function placeTrucks()") :]
        place = place[: place.index("\n}\n")]
        assert "isMoving(truck, now)" in place and "truckLayer.removeLayer(marker)" in place
        assert "truckLayer.addLayer(marker);\n  }\n  for (const [id, marker] of truckMarkers)" not in js
        css = client.get("/static/app.css").text
        assert ".city-count .is-zero" in css


def test_map_fit_leaves_room_for_city_labels(tmp_path):
    """Padding кадра — по замеру бейджей и подписей городов; maxBounds — после fit, иначе кадр центрируется."""
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        js = client.get("/static/app.js").text

    def body(head: str) -> str:
        part = js[js.index(head) :]
        return part[: part.index("\n}\n")]

    assert "paddingTopLeft: [22, 24]" not in js
    overflow = body("function pinOverflow(")
    assert '".city-count, .city-name"' in overflow and "getBoundingClientRect" in overflow
    fit = body("function fitFrame(")
    assert "pinOverflow(PIN_EDGE)" in fit
    assert fit.index("map.fitBounds(frame") < fit.index("lockMapLimits(cities)")
    assert "map.setMaxBounds(null)" in body("function applyMapLimits(")
    lock = body("function lockMapLimits(")
    assert "map.getBounds()" in lock and "map.setMaxBounds(limit)" in lock
    cities = body("function fitCities(")
    assert "map.fitBounds" not in cities and cities.count("fitFrame(frame, cities)") == 1
