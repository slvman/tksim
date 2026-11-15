from __future__ import annotations

from fastapi.testclient import TestClient

from tksim.rates.provider import GapRateProvider
from tksim.sim.runner import WorldSim
from tksim.sim.types import Deal
from tksim.web.app import create_app
from tksim.web.feed import dialog_detail, list_dialogs
from tksim.world.engine import WorldEngine


def _dealt_dialogs(client: TestClient) -> list[dict]:
    session = client.app.state.session
    session.set_speed(3600)
    for _ in range(80):
        session.tick(5)
        dealt = client.get("/api/dialogs", params={"with_deal": True}).json()
        if len(dealt) >= 2:
            return dealt
    return client.get("/api/dialogs", params={"with_deal": True}).json()


def test_dialog_status_filter_has_deal_option(tmp_path):
    """В панели диалогов статус «Сделка» рядом с открыт/закрыт."""
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        page = client.get("/").text
        assert 'id="dialog-status"' in page
        assert '<option value="deal">Сделка</option>' in page
        assert '<option value="open">Открыт</option>' in page
        assert '<option value="closed">Закрыт</option>' in page
        js = client.get("/static/app.js").text
        assert 'dialogStatus.value === "deal"' in js
        assert 'params.set("with_deal", "true")' in js
        assert 'st === "deal" && !row.has_deal' in js
        assert 'const deal = row.has_deal ? " · сделка" : "";' in js
        assert "dialogsSoon(true)" in js


def _plant(sim: WorldSim, forwarder: str, carrier: str, cargo: str) -> str:
    sim.bus.can_open = lambda: True
    conversation = sim.bus.start(forwarder_id=forwarder, carrier_id=carrier, cargo_id=cargo, title=cargo)
    assert conversation is not None
    sim.bus.close(conversation.conversation_id)
    return conversation.conversation_id


def _deal(
    sim: WorldSim,
    cargo: str,
    kind: str,
    customer: str,
    carrier: str,
    deal_id: str,
) -> None:
    sim.deals[cargo] = Deal(
        deal_id=deal_id,
        cargo_id=cargo,
        kind=kind,
        customer_id=customer,
        carrier_id=carrier,
        truck_id=f"{carrier}-4",
        offer_id=None,
        customer_price_rub=167_669,
        carrier_rate_rub=None,
        vat_basis="none",
        created_at=sim.engine.clock.now,
    )


def test_foreign_own_fleet_does_not_mark_the_dialog(engine: WorldEngine) -> None:
    """Чужой свой парк на грузе не ставит «сделка». Подпись и фильтр смотрят на одни стороны."""
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    asked = _plant(sim, "Эксп1", "ТК2", "C-0464")
    sibling = _plant(sim, "Эксп1", "ТК3", "C-0464")
    _deal(sim, "C-0464", "own_fleet", "ТК3", "ТК3", "D-0230")

    def flags(conversation_id: str) -> tuple[bool, str | None, str | None]:
        row = next(item for item in list_dialogs(sim, company=None, cargo="C-0464") if item["id"] == conversation_id)
        head = dialog_detail(sim, conversation_id)
        assert head is not None and head["conversation"]["has_deal"] is row["has_deal"]
        assert head["conversation"]["deal_id"] == row["deal_id"]
        return row["has_deal"], row["deal_id"], row["deal_kind"]

    assert flags(asked) == (False, None, None)
    assert flags(sibling) == (False, None, None)
    assert list_dialogs(sim, company=None, cargo="C-0464", with_deal=True) == []

    # Чужая перевозка того же груза тоже не помечает эти диалоги.
    _deal(sim, "C-0464", "carriage", "Эксп2", "ТК1", "D-0999")
    assert flags(asked) == (False, None, None)
    assert flags(sibling) == (False, None, None)
    assert list_dialogs(sim, company=None, cargo="C-0464", with_deal=True) == []

    # Сделка этих сторон помечает только их диалог, и фильтр возвращает его же.
    _deal(sim, "C-0464", "carriage", "Эксп1", "ТК2", "D-0464")
    assert flags(asked) == (True, "D-0464", "carriage")
    assert flags(sibling) == (False, None, None)
    dealt = list_dialogs(sim, company=None, cargo="C-0464", with_deal=True)
    assert [row["id"] for row in dealt] == [asked]
    assert dealt[0]["has_deal"] is True and dealt[0]["deal_kind"] == "carriage"


def test_dialog_panel_filters_combine(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        dealt = _dealt_dialogs(client)
        assert len(dealt) >= 2
        assert len({row["cargo_id"] for row in dealt}) >= 2
        assert all(row.get("has_deal") and row.get("deal_kind") == "carriage" for row in dealt)
        head = dealt[0]
        params = {"with_deal": True, "cargo": head["cargo_id"]}
        by_cargo = client.get("/api/dialogs", params=params).json()
        assert by_cargo and {row["cargo_id"] for row in by_cargo} == {head["cargo_id"]}
        assert {row["id"] for row in by_cargo} <= {row["id"] for row in dealt}
        both = client.get("/api/dialogs", params={**params, "company": head["carrier_id"]}).json()
        assert [row["id"] for row in both] == [row["id"] for row in by_cargo]
        stranger = client.get("/api/dialogs", params={"with_deal": True, "cargo": "C-9999"}).json()
        assert stranger == []
        # Без with_deal тот же груз может дать и диалоги без сделки (другие ТК).
        all_for_cargo = client.get("/api/dialogs", params={"cargo": head["cargo_id"]}).json()
        assert {row["id"] for row in by_cargo} <= {row["id"] for row in all_for_cargo}
        dealt_ids = {row["id"] for row in by_cargo}
        assert all(row["has_deal"] for row in by_cargo)
        assert all(not row["has_deal"] and row["deal_id"] is None for row in all_for_cargo if row["id"] not in dealt_ids)


def test_dialog_messages_carry_envelope_for_panel(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        head = _dealt_dialogs(client)[0]
        messages = client.get(f"/api/dialogs/{head['id']}").json()["messages"]
        assert messages
        for message in messages:
            assert "ETK/1" not in message["text"]
            assert message["envelope"]["type"] and message["envelope"]["run"]
        assert messages[0]["envelope"]["type"] == "ask_price"
        assert "погрузка до " in messages[0]["text"]
        for message in messages:
            assert message["card_date"] and message["card_time"]
            assert len(message["card_time"]) == 5
