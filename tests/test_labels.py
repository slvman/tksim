"""Русские подписи статусов для журнала и диалогов."""

import pytest
from fastapi.testclient import TestClient

from test_phase1_sim import _cargo
from tksim.labels import label
from tksim.sim.types import Offer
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


def test_journal_text_is_russian(tmp_path) -> None:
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


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("no_truck", "нет машины"),
        ("low_rate", "низкая ставка"),
        ("truck_busy", "машина занята"),
        ("late", "не успеть к погрузке"),
        ("expired", "снят"),
        ("day_end", "конец дня"),
    ],
)
def test_decline_text_is_russian(tmp_path, reason: str, expected: str) -> None:
    """Проверяем перевод через API, независимо от исходов и порядка случайных диалогов."""
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        sim = client.app.state.session.sim
        cargo = _cargo(sim.engine.clock.now, cargo_id="C-LABEL")
        sim.add_cargo(cargo)
        conversation = sim.bus.start(
            forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo.cargo_id, title="Проверка отказа",
        )
        assert conversation is not None
        offer = Offer(
            offer_id="O-LABEL", cargo_id=cargo.cargo_id, forwarder_id="Эксп1", carrier_id="ТК1",
            round=1, rate_rub=1_000, state="sent", conversation_id=conversation.conversation_id,
        )
        sim.offers[offer.offer_id] = offer
        sim._decline(offer, reason)

        response = client.get(f"/api/dialogs/{conversation.conversation_id}")
        assert response.status_code == 200
        messages = response.json()["messages"]
        assert len(messages) == 1
        assert messages[0]["envelope"]["type"] == "decline"
        assert messages[0]["envelope"]["reason"] == reason
        assert messages[0]["text"].startswith(f"Отказ: {expected}.")
        assert reason not in messages[0]["text"]
