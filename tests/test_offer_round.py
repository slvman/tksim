"""Строка предложения в общем журнале: раунд, последняя ставка и время первой рассылки этой ТК."""

import re
from datetime import datetime

from fastapi.testclient import TestClient

from tksim.sim.runner import _money, _when
from tksim.web.app import create_app

ROW = re.compile(
    r"^Предложение (Эксп\d) → (ТК\d) · (C-\d{4}) · раунд (\d+) · (\d{1,3}(?:\u00a0\d{3})*) ₽"
    r" \(с ((?:\d{1,2} [а-я]{3} )?\d{2}:\d{2})\): \S"
)


def _dialog_offers(sim, conversation_id: str) -> list:
    return [
        message
        for message in sim.bus.messages.values()
        if message.conversation_id == conversation_id and message.envelope and message.envelope.get("type") == "offer"
    ]


def test_offer_row_names_round_rate_and_first_send(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "round.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        sim = session.sim
        session.set_speed(3600)
        seen: set[int] = set()
        rounds: dict[tuple[str, str, str], list[int]] = {}
        moved: dict[tuple[str, str, str], list[int]] = {}
        dated = 0
        for _ in range(240):
            session.tick(0.5)
            for row in session.journal:
                if row["type"] != "offer" or row["id"] in seen:
                    continue
                seen.add(row["id"])
                detail = row["detail"]
                match = ROW.match(row["title"])
                assert match, row["title"]
                forwarder, carrier, cargo_id, round_no, rate, since = match.groups()
                assert (forwarder, carrier, cargo_id) == (detail["forwarder_id"], detail["carrier_id"], detail["cargo_id"])

                offers = _dialog_offers(sim, detail["conversation_id"])
                first, last = offers[0], offers[-1]
                assert int(round_no) == detail["round"] == last.envelope["round"] >= 1
                assert rate == _money(last.envelope["rate_rub"]) and detail["rate_rub"] == last.envelope["rate_rub"]
                assert detail["first_sent_at"] == first.sim_at.isoformat()
                logged = datetime.fromisoformat(row["sim_at"])
                if first.sim_at.date() == logged.date():
                    assert since == f"{first.sim_at:%H:%M}"
                else:
                    assert since == _when(first.sim_at.isoformat())
                    dated += 1

                thread = (forwarder, carrier, cargo_id)
                rounds.setdefault(thread, []).append(int(round_no))
                moved.setdefault(thread, []).append(row["id"])

        assert any(max(values) >= 2 for values in rounds.values())
        assert dated
        for thread, values in rounds.items():
            assert values == sorted(values), thread
            assert moved[thread] == sorted(moved[thread])

        rows = client.get("/api/events", params={"type": "offer", "limit": 2000}).json()
        threads = [(r["detail"]["forwarder_id"], r["detail"]["carrier_id"], r["detail"]["cargo_id"]) for r in rows]
        assert len(threads) == len(set(threads))
        for row in rows:
            assert row["id"] == moved[(row["detail"]["forwarder_id"], row["detail"]["carrier_id"], row["detail"]["cargo_id"])][-1]
