"""Русские подписи статусов для журнала и диалогов."""

from fastapi.testclient import TestClient

from tksim.labels import label
from tksim.web.app import create_app


def test_status_and_reason_labels() -> None:
    assert label("declined") == "отказ"
    assert label("expired") == "снят"
    assert label("searching") == "поиск"
    assert label("own_fleet") == "свой парк"
    assert label("no_truck") == "нет машины"
    assert label("low_rate") == "низкая ставка"
    assert label("truck_busy") == "машина занята"
    assert label("hold_expired") == "hold_expired"
    assert label("ready") == "готов"
    assert label("proposed") == "предложение сделки"
    assert label("agreed") == "подтверждение перевозки"
    assert label("propose_deal") == "предложение сделки"
    assert label("deal_confirm") == "подтверждение перевозки"
    assert label("ask_price") == "запрос цены"
    assert label("quote") == "ставка ТК"
    assert label("quoted") == "ставка ТК"
    assert label("offer") == "предложение"
    assert label(None) == "—"
    assert label("C-0001") == "C-0001"


def test_journal_and_decline_text_are_russian(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        client.app.state.session.set_speed(3600)
        client.app.state.session.tick(48)
        titles = [row["title"] for row in client.get("/api/events", params={"limit": 500}).json()]
        assert titles
        joined = "\n".join(titles)
        for banned in (
            ": new",
            ": searching",
            ": declined",
            ": ready",
            ": proposed",
            ": agreed",
            ": confirmed",
            ": sent",
            ": expired",
            ": delivered",
            ": free",
            ": held",
            ": in_transit",
            " own_fleet",
            " carriage",
        ):
            assert banned not in joined
        assert any("отказ" in title or "новый" in title or "поиск" in title for title in titles)
        texts = []
        for row in client.get("/api/dialogs").json()[:20]:
            detail = client.get(f"/api/dialogs/{row['id']}").json()
            texts.extend(message["text"] for message in detail["messages"])
        declines = [text for text in texts if text.startswith("Отказ")]
        assert declines
        for text in declines:
            assert "no_truck" not in text
            assert "low_rate" not in text
            assert "truck_busy" not in text
            assert "late" not in text
            assert "reserved_own" not in text
