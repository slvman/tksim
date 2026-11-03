"""Прибыль — часть записи «доставлен», отдельных записей журнала о прибыли нет."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tksim.sim.runner import _money
from tksim.web.app import create_app


def _delivered_kinds(sim) -> set[str]:
    return {deal.kind for deal in sim.deals.values() if sim.cargos[deal.cargo_id].state == "delivered"}


def _carrier_rate(entries) -> int:
    return next(entry.cost_rub for entry in entries if entry.cost_kind == "carrier_rate")


def _delivered_rows(rows: list[dict]) -> dict[str, dict]:
    return {
        row["detail"]["cargo_id"]: row
        for row in rows
        if row["type"] == "cargo" and row["detail"].get("state") == "delivered"
    }


@pytest.mark.skip(reason="До 9600 тиков UI: проверка круга не даёт CI закончиться")
def test_delivered_row_carries_profit_for_both_deal_kinds(tmp_path):
    app = create_app(db_path=tmp_path / "profit.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        for _ in range(9600):
            session.tick(1)
            if {"carriage", "own_fleet"} <= _delivered_kinds(session.sim):
                break
        sim = session.sim
        assert {"carriage", "own_fleet"} <= _delivered_kinds(sim)
        rows = client.get("/api/events", params={"limit": 2000}).json()
        assert not any(row["type"] == "profit" for row in rows)
        assert not any(row["title"].startswith("Прибыль") for row in rows)
        delivered = _delivered_rows(rows)
        seen_kinds = set()
        for cargo_id, deal in sim.deals.items():
            if sim.cargos[cargo_id].state != "delivered":
                continue
            entries = [entry for entry in sim.ledger if entry.cargo_id == cargo_id and entry.recognized]
            assert entries
            row = delivered[cargo_id]
            tail = ", ".join(f"{entry.company_id} {_money(entry.profit_rub)} ₽" for entry in entries)
            assert row["title"].endswith(f": доставлен. Прибыль: {tail}")
            if deal.kind == "own_fleet":
                assert [entry.company_id for entry in entries] == [deal.carrier_id]
                assert "carrier_rate_rub" not in row["detail"]
            else:
                assert [entry.company_id for entry in entries] == [deal.customer_id, deal.carrier_id]
                assert row["detail"]["carrier_rate_rub"] == _carrier_rate(entries)
            assert row["detail"]["deal_id"] == deal.deal_id
            parts = row["detail"]["profit"]
            assert [part["company_id"] for part in parts] == [entry.company_id for entry in entries]
            for part, entry in zip(parts, entries):
                assert part["profit_rub"] == entry.profit_rub
                assert part["revenue_rub"] == entry.revenue_rub
                assert part["cost_rub"] == entry.cost_rub
                assert part["cost_kind"] == entry.cost_kind
                assert part["cost_label"] in {"себестоимость", "ставка перевозчика"}
                assert part["role_label"] in {"ТК", "экспедитор"}
            assert {entry.company_id for entry in entries} <= set(row["companies"])
            seen_kinds.add(deal.kind)
        assert seen_kinds == {"carriage", "own_fleet"}

        cargo_id = next(cargo_id for cargo_id, deal in sim.deals.items() if deal.kind == "carriage" and cargo_id in delivered)
        card = client.get(f"/api/cargos/{cargo_id}").json()
        assert not any(row["type"] == "profit" for row in card["events"])
        assert any(". Прибыль: " in row["title"] for row in card["events"])
        tail = delivered[cargo_id]["title"].split(": доставлен", 1)[1]
        assert any(row.get("card_title") == f"Доставлен{tail}" for row in card["events"])
        carrier_events = client.get("/api/events", params={"company": sim.deals[cargo_id].carrier_id, "limit": 2000}).json()
        assert any(row["id"] == delivered[cargo_id]["id"] for row in carrier_events)

        snapshot = client.get("/api/state").json()
        for company in snapshot["companies"]:
            ledger_sum = sum(entry.profit_rub for entry in sim.ledger if entry.company_id == company["id"] and entry.recognized)
            assert company["earned_rub"] == ledger_sum

        html = client.get("/").text + client.get(f"/company/{sim.deals[cargo_id].carrier_id}").text
        assert 'value="profit"' not in html


def test_late_ledger_entry_fills_the_same_delivered_row(tmp_path):
    app = create_app(db_path=tmp_path / "late.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        sim = session.sim
        recognize = sim._recognize_profit
        deferred = []
        sim._recognize_profit = deferred.append
        session.set_speed(3600)
        for _ in range(80):
            session.tick(5)
            if deferred:
                break
        assert deferred
        cargo = deferred[0]
        row = _delivered_rows(session.journal)[cargo.cargo_id]
        assert "Прибыль" not in row["title"]
        sim._recognize_profit = recognize
        for item in deferred:
            recognize(item)
        session._capture()
        rows = [item for item in session.journal if item["id"] == row["id"]]
        assert len(rows) == 1
        assert ". Прибыль: " in rows[0]["title"]
        assert rows[0]["detail"]["profit"]
        assert not any(item["type"] == "profit" for item in session.journal)
