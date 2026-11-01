"""Запись о сделке в журнале: кто с кем, груз, направление, цена; детали — машина, цены, маржа."""

import re

from fastapi.testclient import TestClient

from tksim.money import rubles
from tksim.sim.runner import _money
from tksim.web.app import create_app

TITLE = re.compile(r"^Сделка D-\d{4}: \S+ (→ \S+|своим парком), C-\d{4} [А-ЯЁ][^,→]* → [А-ЯЁ][^,→]*, \d{1,3}(\u00a0\d{3})* ₽$")


def test_deal_journal_names_parties_route_and_price(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        for _ in range(40):
            session.tick(12)
            if any(deal.kind == "carriage" for deal in session.sim.deals.values()):
                break
        rows = {row["detail"]["deal_id"]: row for row in client.get("/api/events", params={"type": "deal", "limit": 500}).json()}
        deals = list(session.sim.deals.values())
        assert any(deal.kind == "carriage" for deal in deals)
        scenario = session.engine.scenario
        for deal in deals:
            row = rows[deal.deal_id]
            detail = row["detail"]
            cargo = session.sim.cargos[deal.cargo_id]
            route = f"{scenario.city(cargo.origin).name} → {scenario.city(cargo.dest).name}"
            price = rubles(deal.customer_price_rub)
            assert TITLE.match(row["title"]), row["title"]
            assert detail["truck_id"] == deal.truck_id
            assert detail["customer_price_rub"] == price
            assert (detail["cargo_id"], detail["origin"], detail["dest"]) == (deal.cargo_id, cargo.origin, cargo.dest)
            if deal.kind == "own_fleet":
                assert row["title"] == f"Сделка {deal.deal_id}: {deal.carrier_id} своим парком, {deal.cargo_id} {route}, {_money(price)} ₽"
                assert "margin_rub" not in detail and "forwarder_id" not in detail
                continue
            rate = rubles(deal.carrier_rate_rub)
            assert row["title"] == f"Сделка {deal.deal_id}: {deal.customer_id} → {deal.carrier_id}, {deal.cargo_id} {route}, {_money(rate)} ₽"
            assert (detail["forwarder_id"], detail["carrier_id"]) == (deal.customer_id, deal.carrier_id)
            assert detail["carrier_rate_rub"] == rate
            assert detail["margin_rub"] == price - rate
            assert detail["margin_pct"] == round((price - rate) / price * 100, 1)
