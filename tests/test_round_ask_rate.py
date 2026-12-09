"""На вопрос ТК «ещё в силе? какая ставка?» экспедитор называет свою ставку и по запросу цены."""

from __future__ import annotations

from datetime import timedelta

import pytest

from test_ask_price import _ask, _human, _round_asks
from test_phase1_sim import _cargo
from tksim.agents.rules import minimum_combined_rate, offer_rate
from tksim.cargo.ladder import Ladder
from tksim.cargo.model import Cargo
from tksim.rates.provider import GapRateProvider
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.sim.types import Offer, _money
from tksim.world.engine import WorldEngine


def _back(now, price: float) -> Cargo:
    return _cargo(
        now,
        cargo_id="C-BACK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=price,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price),
    )


def _out(now) -> Cargo:
    return _cargo(
        now,
        cargo_id="C-ASK",
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )


def _price_asked(engine: WorldEngine, cargo: Cargo) -> tuple[WorldSim, Offer]:
    """Экспедитор запросил цену, ТК1 назвала свою. Своей ставки экспедитор в диалоге ещё не называл."""
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim._targets = lambda forwarder_id, cargo: ["ТК1"]
    sim.add_cargo(cargo)
    sim._forwarders()
    sim._carriers()
    ask = next(offer for offer in sim.offers.values() if offer.cargo_id == cargo.cargo_id)
    assert ask.ask_price and ask.state == "quoted" and ask.rate_rub == 0
    return sim, ask


def _carrier_asks(sim: WorldSim, offer: Offer, round_id: str = "ТК1:inbound") -> dict:
    conversation_id = sim.carrier._reopen(offer)
    assert conversation_id
    sim._post_message(
        conversation_id=conversation_id,
        sender=offer.carrier_id,
        recipient=offer.forwarder_id,
        text=f"Груз {offer.cargo_id} ещё в силе? Какая ставка?",
        envelope={
            "run": sim.engine.run_id,
            "type": "round_ask",
            "round_id": round_id,
            "offer_id": offer.offer_id,
            "cargo_id": offer.cargo_id,
        },
    )
    assert sim._forwarder_inbox(offer.forwarder_id)
    return _answers(sim)[-1]


def _answers(sim: WorldSim) -> list[dict]:
    return [
        message.envelope
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "round_answer"
    ]


def _answer_texts(sim: WorldSim) -> list[str]:
    return [
        _human(message.text)
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == "round_answer"
    ]


@pytest.mark.parametrize("unavailable", ["taken", "closed", "expired", "missing_offer"])
def test_abandoned_refresh_releases_waiting_offers(engine: WorldEngine, unavailable: str) -> None:
    cargo = _back(engine.clock.now, 15_000)
    sim, ask = _price_asked(engine, cargo)
    assert sim.carrier._send_refresh(ask)

    other = _out(engine.clock.now)
    sim.add_cargo(other)
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=other.cargo_id, title=other.cargo_id)
    assert dialog is not None
    waiting = Offer(
        "waiting", other.cargo_id, "Эксп1", "ТК1", 1, 30_000, "sent", conversation_id=dialog.conversation_id
    )
    sim.offers[waiting.offer_id] = waiting
    sim.carrier._defer_offer(waiting.offer_id)
    sim._read_inbox("ТК1")
    assert waiting.state == "sent" and sim.carrier._refresh

    if unavailable == "taken":
        truck = engine.trucks["ТК2-1"]
        truck.city = cargo.origin
        plan = plan_trip(engine, truck, cargo)
        assert plan is not None
        assert sim._commit(plan, kind="carriage", customer="Эксп1", rate=15_000, offer_id=None)
        sim.forwarder._release_others(cargo.cargo_id, keep=None)
        assert ask.state == "released"
    elif unavailable == "closed":
        sim.bus.close(ask.conversation_id or "")
    elif unavailable == "expired":
        cargo.state = "expired"
    else:
        del sim.offers[ask.offer_id]

    if unavailable in {"taken", "closed"}:
        # Закрытый запрос цены не получает ни реплики снятия, ни ответа на повторный опрос.
        sim._forwarder_inbox("Эксп1")
        assert _answers(sim) == []
        assert not any(
            message.envelope and message.envelope["type"] == "release"
            for message in sim.bus.messages_in(ask.conversation_id or "")
        )
    sim._read_inbox("ТК1")

    assert sim.carrier._refresh == {}
    assert sim.carrier._waiting_offers == []
    assert waiting.state == "ready"


def test_price_request_names_the_round_rate_when_the_carrier_asks(engine: WorldEngine) -> None:
    """Ставка ТК слишком выше потолка: отдельного опроса нет. На вопрос ТК ставка есть в конверте.

    Сумма — ставка раунда: цена × (1 − маржа переговоров). В первом запросе она уже названа,
    поэтому текст ответа её не повторяет. Цена груза выросла — второй ответ называет новую
    сумму. Переговоры экспедитора этот ответ не двигает.
    """
    sim, ask = _price_asked(engine, _back(engine.clock.now, 15_000.0))
    negotiation = sim.negotiations["C-BACK"]
    ceiling = offer_rate(15_000, 10)
    assert ask.counter_rate_rub == 18_720 and ask.counter_rate_rub > ceiling * 1.10
    sim._forwarders()
    assert ask.high_ask_closed and ask.state == "quoted" and ask.rate_rub == 0
    assert not sim.bus.conversations[ask.conversation_id or ""].open
    sent = [item.envelope["type"] for item in sim.bus.messages.values() if item.envelope]
    assert sent == ["ask_price", "quote"]

    answer = _carrier_asks(sim, ask)

    rate = offer_rate(15_000, negotiation.margin_pct)
    assert rate == 12_750 and rate < ceiling
    assert answer["valid"] is True and answer["rate_rub"] == rate
    assert _answer_texts(sim) == ["Да, груз C-BACK в силе."]
    assert ask.rate_rub == rate and ask.ask_price and ask.state == "quoted"
    assert negotiation.offered == {"ТК1": ask.offer_id} and negotiation.queue == []

    sim.cargos["C-BACK"].price_rub = 17_000.0
    again = _carrier_asks(sim, ask, "ТК1:inbound-2")

    current = offer_rate(17_000, negotiation.margin_pct)
    assert again["valid"] is True and again["rate_rub"] == current > rate
    assert ask.rate_rub == current
    assert _answer_texts(sim)[-1] == f"Да, груз C-BACK в силе, ставка {_money(current)} ₽."
    sent = [item.envelope["type"] for item in sim.bus.messages.values() if item.envelope]
    assert sent == ["ask_price", "quote", "round_ask", "round_answer", "round_ask", "round_answer"]


def test_price_request_names_the_carriers_own_quote_when_it_is_acceptable(engine: WorldEngine) -> None:
    """Ставка ТК укладывается в потолок: экспедитор платит ровно её, и в ответе та же сумма.

    Вопрос не из поиска продолжения и не про обратный груз: ТК по ответу сделку не открывает.
    Ставка раунда ниже, поэтому следом уходит принятие встречной. Сумму ответ уже назвал,
    и текст опроса её не повторяет.
    """
    sim, ask = _price_asked(engine, _back(engine.clock.now, 21_000.0))
    negotiation = sim.negotiations["C-BACK"]
    assert ask.counter_rate_rub == 18_720 <= offer_rate(21_000, 10)
    assert offer_rate(21_000, negotiation.margin_pct) < 18_720

    answer = _carrier_asks(sim, ask)

    assert answer["valid"] is True and answer["rate_rub"] == 18_720
    assert _answer_texts(sim) == [f"Да, груз C-BACK в силе, ставка {_money(18_720)} ₽."]

    sim._forwarders()
    last = list(sim.bus.messages_in(ask.conversation_id or ""))[-1]
    assert last.envelope is not None and last.envelope["type"] == "offer"
    assert last.envelope["rate_rub"] == 18_720 and last.envelope["offer_id"] != ask.offer_id
    assert _human(last.text) == "Ставка уже названа."


def test_rate_poll_does_not_block_accepting_quote_when_first_leg_expires(engine: WorldEngine) -> None:
    """Опрос цены не предлагает сделку: после потери первого плеча встречную принимает экспедитор."""
    now = engine.clock.now
    sim, back = _price_asked(engine, _back(now, 21_000.0))
    assert back.counter_rate_rub == 18_720 <= offer_rate(21_000, 10)

    _ask(sim, _out(now), "ask")
    polls = _round_asks(sim)
    assert len(polls) == 1 and polls[0]["round_id"].startswith("rate:")
    assert polls[0]["cargo_id"] == "C-BACK" and polls[0]["with_cargo_id"] == "C-ASK"
    sim.cargos["C-ASK"].state = "expired"

    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")
    assert _answers(sim)[0]["rate_rub"] == 18_720
    assert sim.deals == {}

    sim.run_until(now + timedelta(minutes=29))

    assert set(sim.deals) == {"C-BACK"}
    assert sim.deals["C-BACK"].carrier_rate_rub == 18_720
    offers = [
        message.envelope
        for message in sim.bus.messages_in(back.conversation_id or "")
        if message.envelope and message.envelope.get("type") == "offer"
    ]
    assert len(offers) == 1 and offers[0]["rate_rub"] == 18_720


def test_price_request_without_negotiation_or_price_still_has_no_number(engine: WorldEngine) -> None:
    """Переговоров по грузу у экспедитора нет — ставки он не знает, ноль в ответ не идёт."""
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    _ask(sim, _back(engine.clock.now, 15_000.0), "back")
    ask = sim.offers["back"]
    assert "C-BACK" not in sim.negotiations

    answer = _carrier_asks(sim, ask)

    assert answer["valid"] is True and "rate_rub" not in answer
    assert _answer_texts(sim) == ["Да, груз C-BACK в силе, ставка ещё не названа."]
    assert ask.rate_rub == 0
    assert sim.carrier.memory["ТК1"]["C-BACK"].rate_rub is None


def test_named_rate_becomes_the_round_leg_and_the_pair_closes_at_it(engine: WorldEngine) -> None:
    """Обратный груз известен ТК только по запросу цены. Названная в ответе ставка — плечо круга.

    ТК спрашивает один раз, запоминает сумму и называет по прямому грузу ставку круга, а не
    прямую. Сделка по обратному грузу закрывается по той же сумме.
    """
    now = engine.clock.now
    sim, back = _price_asked(engine, _back(now, 15_000.0))
    sim._forwarders()
    assert back.high_ask_closed and sim.carrier.memory["ТК1"]["C-BACK"].rate_rub is None
    rate = offer_rate(15_000, sim.negotiations["C-BACK"].margin_pct)

    _ask(sim, _out(now), "ask")
    polls = _round_asks(sim)
    assert [item["cargo_id"] for item in polls] == ["C-BACK"] and polls[0]["with_cargo_id"] == "C-ASK"
    assert sim.offers["ask"].state == "sent"

    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")

    assert [item["rate_rub"] for item in _answers(sim)] == [rate]
    assert len(_round_asks(sim)) == 1
    remembered = sim.carrier.memory["ТК1"]["C-BACK"]
    assert remembered.rate_rub == rate and remembered.offer_id == back.offer_id
    direct = sim.carrier._direct_rate_detail("ТК1", sim.cargos["C-ASK"])
    assert direct is not None and direct["rate_rub"] == 11_200
    round_rate = minimum_combined_rate(rate, 10_000, 10_000)
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.counter_rate_rub == round_rate < 11_200
    assert quote.round_cargo_id == "C-BACK" and quote.round_offer_id == back.offer_id
    assert sim.deals == {}

    assert sim._on_offer(
        "ТК1",
        {
            "run": sim.engine.run_id,
            "type": "offer",
            "offer_id": "ask-priced",
            "cargo_id": "C-ASK",
            "forwarder_id": "Эксп1",
            "rate_rub": round_rate,
            "round": 2,
        },
        quote.conversation_id,
    )
    priced = sim.offers["ask-priced"]
    assert priced.round_cargo_id == "C-BACK" and len(_round_asks(sim)) == 1
    priced.state = "proposed"
    assert sim.carrier._on_propose("ТК1", {"offer_id": "ask-priced"})

    assert set(sim.deals) == {"C-ASK", "C-BACK"}
    assert sim.deals["C-BACK"].carrier_rate_rub == rate
    assert sim.deals["C-ASK"].carrier_rate_rub == round_rate
    assert sim.deals["C-BACK"].truck_id == sim.deals["C-ASK"].truck_id
    assert back.state == "confirmed" and back.rate_rub == rate
    tail = [
        (message.envelope["type"], message.envelope.get("rate_rub"))
        for message in sim.bus.messages_in(back.conversation_id or "")
        if message.envelope
    ][-4:]
    assert tail == [("round_answer", rate), ("propose_deal", rate), ("deal_confirm", None), ("scheduled", None)]


def test_withdrawn_price_request_still_names_the_current_rate(engine: WorldEngine) -> None:
    """Новый раунд снял запрос цены, груз ещё ищет машину. Ответ — «в силе» и ставка на этот момент.

    Сумма считается по текущей цене груза. Для ТК запрос снова в силе, плечо входит в круг.
    """
    now = engine.clock.now
    sim, back = _price_asked(engine, _back(now, 15_000.0))
    sim._forwarders()
    back.state = "released"
    sim.cargos["C-BACK"].price_rub = 16_000.0
    rate = offer_rate(16_000, sim.negotiations["C-BACK"].margin_pct)

    _ask(sim, _out(now), "ask")
    assert [item["cargo_id"] for item in _round_asks(sim)] == ["C-BACK"]
    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")

    answers = _answers(sim)
    assert len(answers) == 1 and answers[0]["valid"] is True and answers[0]["rate_rub"] == rate
    assert _answer_texts(sim) == [f"Да, груз C-BACK в силе, ставка {_money(rate)} ₽."]
    assert back.state == "quoted" and back.rate_rub == rate
    assert sim.carrier.memory["ТК1"]["C-BACK"].rate_rub == rate
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.round_cargo_id == "C-BACK"
    assert quote.counter_rate_rub == minimum_combined_rate(rate, 10_000, 10_000)


def test_withdrawn_priced_offer_names_the_current_rate_not_the_old_one(engine: WorldEngine) -> None:
    """Опрос со ставкой снят, цена груза выросла. В ответе ставка по новой цене, прежняя не повторяется."""
    sim, ask = _price_asked(engine, _back(engine.clock.now, 21_000.0))
    sim._forwarders()
    sim._carriers()
    priced = next(offer for offer in sim.offers.values() if not offer.ask_price)
    assert priced.rate_rub == 18_720
    priced.state = "released"
    sim.negotiations["C-BACK"].counters.clear()
    sim.cargos["C-BACK"].price_rub = 30_000.0
    rate = offer_rate(30_000, sim.negotiations["C-BACK"].margin_pct)

    answer = _carrier_asks(sim, priced)

    assert answer["valid"] is True and answer["rate_rub"] == rate != 18_720
    assert priced.state == "declined" and priced.rate_rub == rate


def test_withdrawn_request_is_not_offered_when_the_cargo_is_gone_or_not_negotiated(engine: WorldEngine) -> None:
    """Груз снят или переговоров по нему нет — «уже не предлагаю», запрос остаётся снятым."""
    sim, ask = _price_asked(engine, _back(engine.clock.now, 15_000.0))
    ask.state = "released"
    sim.cargos["C-BACK"].state = "expired"

    answer = _carrier_asks(sim, ask)

    assert answer["valid"] is False and "rate_rub" not in answer
    assert _answer_texts(sim) == ["Нет, груз C-BACK уже не предлагаю."]
    assert ask.state == "released"

    sim.cargos["C-BACK"].state = "searching"
    del sim.negotiations["C-BACK"]
    answer = _carrier_asks(sim, ask, "ТК1:inbound-2")
    assert answer["valid"] is False and ask.state == "released"


def test_declined_offer_names_the_current_rate_and_a_live_one_keeps_its_own(engine: WorldEngine) -> None:
    """Опрос со ставкой, на который ТК отказала: после роста цены ответ называет новую сумму.

    Пока ТК по опросу ещё отвечает или уже готова, ставка в торге и ответ её повторяет.
    """
    sim, ask = _price_asked(engine, _back(engine.clock.now, 21_000.0))
    sim._forwarders()
    sim._carriers()
    priced = next(offer for offer in sim.offers.values() if not offer.ask_price)
    assert priced.rate_rub == 18_720
    sim.negotiations["C-BACK"].counters.clear()
    sim.cargos["C-BACK"].price_rub = 30_000.0
    rate = offer_rate(30_000, sim.negotiations["C-BACK"].margin_pct)

    priced.state = "ready"
    live = _carrier_asks(sim, priced)
    assert live["valid"] is True and live["rate_rub"] == 18_720 and priced.rate_rub == 18_720

    priced.state = "declined"
    priced.reason = "low_rate"
    answer = _carrier_asks(sim, priced, "ТК1:inbound-2")
    assert answer["valid"] is True and answer["rate_rub"] == rate != 18_720
    assert priced.state == "declined" and priced.rate_rub == rate
