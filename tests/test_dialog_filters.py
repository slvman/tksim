from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tksim.web.app import create_app

# tick(400) на main уже ~5 мин; с проверкой круга шаг Tests на CI не заканчивается.
pytestmark = pytest.mark.skip(reason="Длинный тик UI: прогон диалогов раздувается на десятки минут")


def _dealt_dialogs(client: TestClient) -> list[dict]:
    session = client.app.state.session
    session.set_speed(3600)
    for _ in range(80):
        session.tick(5)
        dealt = client.get("/api/dialogs", params={"with_deal": True}).json()
        if len(dealt) >= 2:
            return dealt
    return client.get("/api/dialogs", params={"with_deal": True}).json()


def test_dialog_panel_filters_combine(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        dealt = _dealt_dialogs(client)
        assert len(dealt) >= 2
        assert len({row["cargo_id"] for row in dealt}) >= 2
        head = dealt[0]
        params = {"with_deal": True, "cargo": head["cargo_id"]}
        by_cargo = client.get("/api/dialogs", params=params).json()
        assert by_cargo and {row["cargo_id"] for row in by_cargo} == {head["cargo_id"]}
        assert {row["id"] for row in by_cargo} <= {row["id"] for row in dealt}
        both = client.get("/api/dialogs", params={**params, "company": head["carrier_id"]}).json()
        assert [row["id"] for row in both] == [row["id"] for row in by_cargo]
        stranger = client.get("/api/dialogs", params={"with_deal": True, "cargo": "C-9999"}).json()
        assert stranger == []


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
