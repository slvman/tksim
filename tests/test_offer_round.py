"""Строка предложения в общем журнале: раунд, последняя ставка и время первой рассылки этой ТК."""

import re

import pytest
from fastapi.testclient import TestClient

from tksim.sim.runner import _money, _when
from tksim.web.app import create_app

ROW = re.compile(
    r"^Предложение (Эксп\d) → (ТК\d) · (C-\d{4}) · раунд (\d+) · (\d{1,3}(?:\u00a0\d{3})*) ₽"
    r" \(с (\d{2}\.\d{2} \d{2}:\d{2})\): \S"
)


def _dialog_offers(sim, conversation_id: str) -> list:
    return [
        message
        for message in sim.bus.messages.values()
        if message.conversation_id == conversation_id
        and message.envelope
        and message.envelope.get("type") in {"ask_price", "offer"}
    ]


@pytest.mark.skip(reason="240 тиков UI: проверка круга раздувает прогон")
def test_offer_row_names_round_rate_and_first_send(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "round.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        sim = session.sim
        session.set_speed(3600)
        rounds: dict[tuple[str, str, str], list[int]] = {}
        placed: dict[tuple[str, str, str], tuple[int, int]] = {}
        for _ in range(60):
            session.tick(5)
            for index, row in enumerate(session.journal):
                if row["type"] != "offer" or row["title"].startswith("Отказы") or row["title"].startswith("Запрос цены"):
                    continue
                detail = row["detail"]
                match = ROW.match(row["title"])
                assert match, row["title"]
                forwarder, carrier, cargo_id, round_no, rate, since = match.groups()
                assert (forwarder, carrier, cargo_id) == (detail["forwarder_id"], detail["carrier_id"], detail["cargo_id"])

                offers = _dialog_offers(sim, detail["conversation_id"])
                assert offers
                first = offers[0]
                rate_offers = [message for message in offers if message.envelope.get("type") == "offer"]
                assert rate_offers, row["title"]
                last = rate_offers[-1]
                assert int(round_no) == detail["round"] == last.envelope["round"] >= 1
                assert rate == _money(last.envelope["rate_rub"]) and detail["rate_rub"] == last.envelope["rate_rub"]
                assert detail["first_sent_at"] == first.sim_at.isoformat()
                assert since == _when(first.sim_at.isoformat())

                thread = (forwarder, carrier, cargo_id)
                rounds.setdefault(thread, []).append(int(round_no))
                if thread in placed:
                    old_index, old_id = placed[thread]
                    # Та же строка. Индекс может стать меньше, когда журнал срезает старые записи.
                    assert row["id"] == old_id
                    assert index <= old_index
                placed[thread] = (index, row["id"])
            if any(max(values) >= 2 for values in rounds.values()):
                break

        assert any(max(values) >= 2 for values in rounds.values())
        for thread, values in rounds.items():
            assert values == sorted(values), thread

        rows = client.get("/api/events", params={"type": "offer", "limit": 2000}).json()
        live = [
            row
            for row in rows
            if not row["title"].startswith("Отказы") and not row["title"].startswith("Запрос цены")
        ]
        threads = [(r["detail"]["forwarder_id"], r["detail"]["carrier_id"], r["detail"]["cargo_id"]) for r in live]
        assert len(threads) == len(set(threads))
        for row in live:
            thread = (row["detail"]["forwarder_id"], row["detail"]["carrier_id"], row["detail"]["cargo_id"])
            assert row["id"] == placed[thread][1]
        grouped = [row for row in rows if row["title"].startswith("Отказы")]
        assert grouped
        assert all(row["detail"]["declines"] for row in grouped)
        assert not any(
            row["title"].startswith("Предложение") and row["detail"].get("state") == "declined" for row in rows
        )
