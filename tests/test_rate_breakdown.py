"""Разбивка ставки в раундах карточки груза: маржа и порожний из модели."""

from __future__ import annotations

from fastapi.testclient import TestClient

from test_phase1_sim import _cargo
from tksim.agents.rules import minimum_rate, offer_rate
from tksim.cargo.ladder import Ladder
from tksim.rates.provider import GapRateProvider
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.web.feed import _rate_breakdown_note
from tksim.world.engine import WorldEngine


def _priced(engine: WorldEngine, *, price: float, cargo_id: str = "C-BR") -> tuple[WorldSim, object]:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    cargo = _cargo(
        engine.clock.now,
        cargo_id=cargo_id,
        price_rub=price,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price + 4_000),
    )
    sim.add_cargo(cargo)
    return sim, cargo


def test_carrier_quote_breakdown_without_empty(engine: WorldEngine) -> None:
    sim, cargo = _priced(engine, price=12_500)
    sim._settle()
    quote = next(
        message.envelope
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "quote"
    )
    loaded = sim._cost(cargo, "ТК1")
    assert loaded == 10_000
    assert quote["loaded_cost_rub"] == loaded
    assert quote["empty_km"] == 0
    assert quote["empty_cost_rub"] == 0
    assert quote["via_round"] is False
    assert quote["rate_rub"] == minimum_rate(loaded, quote["margin_pct"])
    assert quote["margin_rub"] == quote["rate_rub"] - loaded
    assert quote["rate_rub"] == loaded + quote["empty_cost_rub"] + quote["margin_rub"]
    note = _rate_breakdown_note(quote)
    assert note is not None
    assert note.startswith("рейс 10\u00a0000")
    assert "порож" not in note
    assert "₽" not in note
    assert f"маржа {_money_note(quote['margin_rub'])} ({_pct(quote['margin_pct'])})" in note


def test_carrier_quote_breakdown_with_empty_leg(engine: WorldEngine) -> None:
    sim, cargo = _priced(engine, price=40_000, cargo_id="C-EMPTY")
    for truck in engine.trucks.values():
        if truck.company_id == "ТК1":
            truck.city = "vlg"
    sim._settle()
    quote = next(
        message.envelope
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "quote"
    )
    plan = plan_trip(engine, next(t for t in engine.trucks.values() if t.company_id == "ТК1"), cargo)
    assert plan is not None and plan.deadhead_km > 0
    loaded = sim._cost(cargo, "ТК1")
    empty = sim._empty_cost("ТК1", plan.deadhead_km)
    assert quote["empty_km"] == plan.deadhead_km
    assert quote["empty_cost_rub"] == empty
    assert quote["loaded_cost_rub"] == loaded
    assert quote["rate_rub"] == minimum_rate(loaded + empty, quote["margin_pct"])
    assert quote["margin_rub"] == quote["rate_rub"] - (loaded + empty)
    note = _rate_breakdown_note(quote)
    assert note is not None
    assert f"порож. {_money_note(empty)} ({plan.deadhead_km} км)" in note
    assert "₽" not in note
    assert "база" not in note


def test_forwarder_offer_breakdown_margin_and_ceiling(engine: WorldEngine) -> None:
    # 12 000: встречная выше потолка, но в пределах 10 % — уходит максимум экспедитора.
    sim, cargo = _priced(engine, price=12_000)
    sim._settle()
    offer_env = next(
        message.envelope
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "offer"
    )
    ceiling = offer_rate(12_000, 10)
    assert offer_env["rate_rub"] == ceiling
    assert offer_env["price_rub"] == 12_000
    assert offer_env["rate_basis"] == "ceiling"
    assert offer_env["margin_pct"] == 10
    assert offer_env["margin_rub"] == 12_000 - ceiling
    note = _rate_breakdown_note(offer_env)
    assert note is not None and note.startswith("маржа ")
    assert "потолок" not in note and "цена" not in note and "₽" not in note


def test_forwarder_offer_breakdown_accepts_carrier_quote(engine: WorldEngine) -> None:
    sim, cargo = _priced(engine, price=12_500)
    sim._settle()
    offer_env = next(
        message.envelope
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "offer"
    )
    assert offer_env["rate_rub"] == 11_200
    assert offer_env["rate_basis"] == "counter"
    assert offer_env["price_rub"] == 12_500
    assert offer_env["margin_rub"] == 12_500 - 11_200
    note = _rate_breakdown_note(offer_env)
    assert note is not None and note.startswith("маржа ")
    assert "ставка ТК" not in note and "цена" not in note and "₽" not in note


def test_cargo_card_exposes_breakdown_in_round_messages(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "break.sqlite", seed=3, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        quotes = []
        offers = []
        for _ in range(30):
            session.tick(5)
            for cargo_id in session.sim.cargos:
                for row in client.get(f"/api/cargos/{cargo_id}").json()["events"]:
                    if row["type"] != "message":
                        continue
                    detail = row["detail"]
                    # Ответ на запрос цены склеен со строкой запроса: разбивка — в её detail.
                    quote = detail.get("kind") == "quote" or detail.get("reply_kind") == "quote"
                    if quote and "loaded_cost_rub" in detail:
                        quotes.append((row["card_title"], detail))
                    if detail.get("kind") == "offer" and "rate_basis" in detail:
                        offers.append((row["card_title"], detail))
            if quotes and offers:
                break
        assert quotes and offers
        title, detail = quotes[0]
        assert "рейс" in title
        assert "база" not in title and "₽" not in title
        # Деньги: рейс, порожний и маржа. Поправка за положение машины — отдельно: это оценка.
        # Оценка, по которой принято решение, — ставка плюс поправка.
        position = detail.get("position_rub", 0)
        money = detail["loaded_cost_rub"] + detail["empty_cost_rub"] + detail["margin_rub"]
        if detail.get("via_round"):
            assert detail["rate_rub"] == money
        else:
            assert detail["rate_rub"] == max(0, money - position)
        assert ("положение" in title) == (position != 0)
        if position:
            assert detail["decision_rub"] == detail["rate_rub"] + position
            assert f"оценка {_money_note(detail["decision_rub"])}" in title
        if detail["empty_km"]:
            assert "порож." in title
            assert detail["empty_cost_rub"] > 0
        else:
            assert "порож" not in title
            assert detail["empty_cost_rub"] == 0
        offer_title, offer_detail = offers[0]
        assert offer_detail["rate_basis"] in {"margin", "counter", "ceiling"}
        assert "предлагаю" in offer_title.lower() and "маржа" in offer_title
        assert "₽" not in offer_title and "цена" not in offer_title
        assert offer_detail["margin_rub"] == offer_detail["price_rub"] - offer_detail["rate_rub"]


def test_round_quote_percent_is_this_leg_over_its_cost() -> None:
    """Круг: скобки — прибыль плеча / (рейс + порожний), не маржа машины из конверта.

    C-0694, ТК2: 65 708 / (49 000 + 22 299) = 92,16%. 15,03% — маржа машины, в строку не входит.
    """
    note = _rate_breakdown_note(
        {
            "type": "quote",
            "loaded_cost_rub": 49_000,
            "empty_km": 362,
            "empty_cost_rub": 22_299,
            "margin_rub": 65_708,
            "margin_pct": 15.029444444444444,
            "via_round": True,
        }
    )
    assert note is not None
    assert note.replace("\u00a0", " ") == (
        "рейс 49 000 + порож. 22 299 (362 км) + маржа 65 708 (92.16% к себестоимости плеча) + круг"
    )
    assert "15.03" not in note


def _money_note(value: int) -> str:
    return f"{value:,}".replace(",", "\u00a0")


def _pct(value: float) -> str:
    text = f"{round(float(value), 2):.2f}".rstrip("0").rstrip(".")
    return f"{text}%"
