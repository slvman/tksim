"""Первое сообщение диалога — запрос цены у ТК, сразу со ставкой экспедитора."""

from __future__ import annotations

from datetime import timedelta

from test_phase1_sim import _cargo
from tksim.agents.forwarder import _amount_written
from tksim.agents.rules import minimum_combined_rate, minimum_rate, offer_rate
from tksim.bus.envelope import PREFIX
from tksim.cargo.ladder import Ladder
from tksim.rates.provider import GapRateProvider
from tksim.sim.planner import load_deadline, plan_trip
from tksim.sim.runner import WorldSim
from tksim.sim.types import _money
from tksim.world.clock import MSK
from tksim.world.engine import WorldEngine


def _sim(engine: WorldEngine, *, price: float, carriers=("ТК1",)) -> tuple[WorldSim, object]:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim._targets = lambda forwarder_id, cargo: list(carriers)
    cargo = _cargo(
        engine.clock.now,
        cargo_id="C-ASK",
        price_rub=price,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price + 4_000),
    )
    sim.add_cargo(cargo)
    return sim, cargo


def _human(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.startswith(PREFIX))


def _dialog(sim: WorldSim, conversation_id: str) -> list[tuple[str, int | None, str]]:
    rows = []
    for message in sim.bus.messages.values():
        if message.conversation_id != conversation_id or not message.envelope:
            continue
        rows.append(
            (
                message.envelope["type"],
                message.envelope.get("rate_rub"),
                _human(message.text),
            )
        )
    return rows


def test_ask_price_then_accept_carrier_quote_and_close_deal(engine: WorldEngine) -> None:
    """Ставка ТК укладывается в потолок экспедитора — сделка по этой ставке."""
    sim, cargo = _sim(engine, price=12_500)
    start = engine.clock.now
    sim._settle()

    ask = sim.offers["O-C-ASK-1-1"]
    assert ask.ask_price and ask.state == "released" and ask.rate_rub == 0
    assert ask.counter_rate_rub == 11_200
    rate = offer_rate(12_500, sim.negotiations[cargo.cargo_id].margin_pct)
    load = f"погрузка до {load_deadline(engine, cargo).astimezone(MSK):%d.%m}"
    assert _dialog(sim, ask.conversation_id)[:2] == [
        (
            "ask_price",
            rate,
            f"Груз C-ASK Москва → Казань, {load}, моя ставка {_money(rate)} ₽. Какая ставка на перевозку?",
        ),
        ("quote", 11_200, "Готов от 11\u00a0200 ₽."),
    ]

    offered = next(offer for offer in sim.offers.values() if offer.round == 2)
    assert offered.rate_rub == 11_200 and offered.ask_price is False
    assert offered.conversation_id == ask.conversation_id
    assert _dialog(sim, ask.conversation_id)[2][0] == "offer"
    assert _dialog(sim, ask.conversation_id)[2][2] == "Моя ставка 11\u00a0200 ₽."

    ceiling = offer_rate(12_500, 10)
    assert 11_200 <= ceiling

    sim.run_until(start + timedelta(minutes=29))
    deal = sim.deals[cargo.cargo_id]
    assert deal.kind == "carriage" and deal.carrier_rate_rub == 11_200
    assert offered.state == "confirmed"
    assert sim.negotiations[cargo.cargo_id].margin_pct == 15
    engine.audit()


def test_opening_rate_is_named_once_in_the_same_dialog(engine: WorldEngine) -> None:
    """Ставка из маржи переговоров звучит в первом запросе и в этом диалоге больше не повторяется.

    Сумма — ``offer_rate`` от маржи, которую назначил блок стартовой маржи (желаемая и надбавка
    за разброс). Повтор той же суммы отдельным опросом в текст не входит.
    """
    price = 12_500.0
    sim, cargo = _sim(engine, price=price)
    start = engine.clock.now
    sim._settle()
    negotiation = sim.negotiations[cargo.cargo_id]
    rate = offer_rate(price, negotiation.margin_pct)
    token = f"{_money(rate)} ₽"
    ask = sim.offers["O-C-ASK-1-1"]
    first = next(
        message
        for message in sim.bus.messages.values()
        if message.conversation_id == ask.conversation_id and message.envelope.get("type") == "ask_price"
    )
    assert first.envelope["rate_rub"] == rate
    assert first.envelope["rate_basis"] == "margin"
    assert first.envelope["margin_pct"] == negotiation.margin_pct
    visible = _human(first.text)
    assert visible.count(token) == 1
    assert visible.endswith("Какая ставка на перевозку?")

    sim.forwarder._send_offer("Эксп1", ask.carrier_id, cargo, negotiation, float(rate))
    sim.run_until(start + timedelta(minutes=29))
    forwarder = [
        _human(message.text)
        for message in sim.bus.messages.values()
        if message.conversation_id == ask.conversation_id and message.sender == "Эксп1"
    ]
    assert len(forwarder) > 1
    assert sum(text.count(token) for text in forwarder) == 1
    assert "Ставка уже названа." in forwarder
    engine.audit()


def test_shorter_amount_inside_a_longer_one_is_still_named(engine: WorldEngine) -> None:
    """11 200 ₽ не считается повтором 111 200 ₽: сравнивается сумма целиком."""
    spoken = f"моя ставка {_money(111_200)} ₽. И отдельно {_money(11_200)} ₽."
    assert _amount_written(spoken, 111_200)
    assert _amount_written(spoken, 11_200)
    assert not _amount_written(f"моя ставка {_money(111_200)} ₽.", 11_200)
    assert not _amount_written(f"моя ставка {_money(111_200)} ₽.", 1_200)

    price = 130_823.0
    sim, cargo = _sim(engine, price=price)
    sim._settle()
    negotiation = sim.negotiations[cargo.cargo_id]
    assert offer_rate(price, negotiation.margin_pct) == 111_200
    ask = sim.offers["O-C-ASK-1-1"]
    sim.forwarder._send_offer("Эксп1", ask.carrier_id, cargo, negotiation, 1_200)
    last = [row for row in _dialog(sim, ask.conversation_id) if row[0] == "offer"][-1]
    assert last[1] == 1_200
    assert last[2] == f"Новая ставка {_money(1_200)} ₽."
    engine.audit()


def test_release_after_deal_does_not_withdraw_a_price_request(engine: WorldEngine) -> None:
    """Груз ушёл другому: «Снимаю» только там, где уже была ставка экспедитора.

    Диалог из запроса цены и ответа ТК закрывается без реплики снятия.
    """
    sim, cargo = _sim(engine, price=12_500, carriers=("ТК1", "ТК2"))
    sim._forwarders()
    sim._carriers()
    quoted = [
        offer
        for offer in sim.offers.values()
        if offer.cargo_id == cargo.cargo_id and offer.ask_price and offer.state == "quoted"
    ]
    assert {offer.carrier_id for offer in quoted} == {"ТК1", "ТК2"}

    sim._release_others(cargo.cargo_id, keep=None)

    for offer in quoted:
        assert offer.state == "released"
        dialog = _dialog(sim, offer.conversation_id or "")
        assert [row[0] for row in dialog] == ["ask_price", "quote"]
        assert all("Снимаю" not in row[2] for row in dialog)
        assert sim.bus.conversations[offer.conversation_id or ""].open is False


def test_ask_price_then_forwarder_sends_its_maximum_when_quote_is_within_10pct(
    engine: WorldEngine,
) -> None:
    """Ставка ТК выше потолка, но не больше чем на 10 % — экспедитор шлёт максимум (пол маржи)."""
    sim, cargo = _sim(engine, price=12_000)
    start = engine.clock.now
    sim._settle()

    ask = sim.offers["O-C-ASK-1-1"]
    assert ask.state == "released" and ask.counter_rate_rub == 11_200
    ceiling = offer_rate(12_000, 10)
    assert ceiling == 10_800
    assert ceiling < ask.counter_rate_rub <= ceiling * 1.10

    maximum = next(offer for offer in sim.offers.values() if offer.round == 2)
    assert maximum.rate_rub == ceiling
    assert maximum.state == "declined" and maximum.reason == "low_rate"
    assert maximum.counter_rate_rub == 11_200
    assert _dialog(sim, ask.conversation_id)[2] == ("offer", 10_800, "Моя ставка 10\u00a0800 ₽.")

    negotiation = sim.negotiations[cargo.cargo_id]
    assert negotiation.pending_cut is True
    assert negotiation.next_round_at == start + timedelta(minutes=30)
    assert negotiation.countered == set()
    assert negotiation.counters == {"ТК1": 11_200}
    assert cargo.cargo_id not in sim.deals

    sim.run_until(start + timedelta(minutes=31))
    assert sim.negotiations[cargo.cargo_id].margin_pct == 10
    assert cargo.cargo_id not in sim.deals
    engine.audit()


def test_ask_price_closes_when_quote_is_more_than_10pct_above_ceiling(engine: WorldEngine) -> None:
    """Ставка ТК строго больше потолка × 1.10 — своей цены нет, диалог закрыт."""
    sim, cargo = _sim(engine, price=10_000)
    sim._settle()

    ask = sim.offers["O-C-ASK-1-1"]
    ceiling = offer_rate(10_000, 10)
    assert ask.state == "quoted" and ask.counter_rate_rub == 11_200
    assert ask.counter_rate_rub > ceiling * 1.10
    assert [row[0] for row in _dialog(sim, ask.conversation_id)] == ["ask_price", "quote"]
    assert sim.bus.conversations[ask.conversation_id].open is False
    assert not any(offer.round >= 2 for offer in sim.offers.values() if offer.cargo_id == cargo.cargo_id)
    assert sim.negotiations[cargo.cargo_id].counters == {"ТК1": 11_200}
    engine.audit()


def test_shared_lot_visible_to_a_carrier_still_gets_a_forwarder_ask(engine: WorldEngine) -> None:
    """Общий лот, который видит ТК, экспедитор всё равно берёт в опрос.

    По этой цене ТК лот своим парком не забирает. Видимость сама по себе опрос не глушит.
    Экспедитор вне списка видимости к грузу не подключается.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    cargo = _cargo(
        engine.clock.now,
        cargo_id="C-LOT",
        owner_company_id=None,
        visibility=("Эксп2", "ТК1"),
        shared=True,
        price_rub=10_000.0,
    )
    sim.add_cargo(cargo)
    sim._settle()

    assert cargo.cargo_id not in sim.deals
    assert sim.negotiations[cargo.cargo_id].forwarder_id == "Эксп2"
    asks = [
        offer
        for offer in sim.offers.values()
        if offer.cargo_id == cargo.cargo_id and offer.ask_price and offer.forwarder_id == "Эксп2"
    ]
    assert asks
    assert all(offer.forwarder_id == "Эксп2" for offer in sim.offers.values() if offer.cargo_id == cargo.cargo_id)
    engine.audit()


def _own(now, **overrides):
    fields = dict(
        cargo_id="C-OWN",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=10_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_000, ceiling_rub=10_000),
    )
    fields.update(overrides)
    price = float(fields["price_rub"])
    fields["ladder"] = Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price)
    return _cargo(now, **fields)


def _ask(sim: WorldSim, cargo, offer_id: str = "ask") -> None:
    sim.add_cargo(cargo)
    dialog = sim.bus.start(
        forwarder_id="Эксп1",
        carrier_id="ТК1",
        cargo_id=cargo.cargo_id,
        title=cargo.cargo_id,
    )
    assert dialog is not None
    assert sim._on_ask_price(
        "ТК1",
        {
            "run": sim.engine.run_id,
            "type": "ask_price",
            "offer_id": offer_id,
            "cargo_id": cargo.cargo_id,
            "forwarder_id": "Эксп1",
            "round": 1,
        },
        dialog.conversation_id,
    )


def test_direction_quote_names_the_round_when_it_is_lower(engine: WorldEngine) -> None:
    """Свой груз уже есть. Круг дешевле порога себестоимости — в ответе круг.

    Казань → Москва от машины в Москве: порожний подгон, обычный порог 18 720 ₽.
    Свой рейс Москва → Казань за 7 001 ₽ идёт первым и ниже своей себестоимости,
    запрос — обратное плечо. Минимум круга 14 000 ₽.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    asked = _cargo(
        now,
        cargo_id="C-ASK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    sim.add_cargo(asked)
    cost_quote = sim._min_rate("ТК1", asked)
    assert cost_quote == 18_720
    own = _own(
        now,
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        price_rub=7_001.0,
    )
    sim.add_cargo(own)
    round_quote = minimum_combined_rate(7_001, 10_000, 10_000)
    assert round_quote == 14_000
    assert round_quote < cost_quote

    _ask(sim, asked)
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.counter_rate_rub == round_quote
    message = next(
        item.envelope
        for item in sim.bus.messages.values()
        if item.envelope and item.envelope.get("type") == "quote"
    )
    assert message["rate_rub"] == round_quote and message["via_round"] is True
    assert _human(next(item.text for item in sim.bus.messages.values() if item.envelope and item.envelope.get("type") == "quote")) == (
        "Готов от 14\u00a0000 ₽."
    )


def test_direction_quote_names_the_cost_when_it_is_lower(engine: WorldEngine) -> None:
    """Круг есть, но он дороже порога себестоимости — в ответе порог.

    Машины в Казани, груз домой в Москву: порожний 0, маржа направления домой 4 %, порог 10 400 ₽.
    Обратный свой груз по себестоимости даёт минимум круга 11 001 ₽.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    kzn = engine.scenario.city("kzn")
    for truck in engine.trucks.values():
        if truck.company_id == "ТК1":
            truck.city = kzn.sim_code
            truck.city_id = kzn.city_id
    now = engine.clock.now
    asked = _cargo(
        now,
        cargo_id="C-ASK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    sim.add_cargo(asked)
    trip = sim._trip_cost(asked, "ТК1", 0)
    assert trip == 10_000
    cost_quote = minimum_rate(trip, 4)
    assert cost_quote == 10_400
    assert sim._min_rate("ТК1", asked) == cost_quote
    own = _own(now, origin="msk", dest="kzn", origin_city_id=3611, dest_city_id=80, price_rub=10_000.0)
    sim.add_cargo(own)
    round_quote = minimum_combined_rate(10_000, 10_000, 10_000)
    assert round_quote == 11_001
    assert cost_quote < round_quote

    _ask(sim, asked)
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.counter_rate_rub == cost_quote
    message = next(
        item.envelope
        for item in sim.bus.messages.values()
        if item.envelope and item.envelope.get("type") == "quote"
    )
    assert message["rate_rub"] == cost_quote and message["via_round"] is False
    assert message["min_rate_rub"] == cost_quote


def test_round_rate_books_the_complement_only_when_the_forwarder_proposes(engine: WorldEngine) -> None:
    """Ставка круга названа. Сделок нет, пока экспедитор не предложит сделку.

    Тогда сначала бронируется свой груз, и только после этого ТК подтверждает эту перевозку.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    own = _own(
        now,
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        price_rub=7_001.0,
    )
    sim.add_cargo(own)
    asked = _cargo(
        now,
        cargo_id="C-ASK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    sim.add_cargo(asked)
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=asked.cargo_id, title=asked.cargo_id)
    assert dialog is not None
    assert sim._on_offer(
        "ТК1",
        {
            "run": sim.engine.run_id,
            "type": "offer",
            "offer_id": "out",
            "cargo_id": asked.cargo_id,
            "forwarder_id": "Эксп1",
            "rate_rub": 14_000,
            "round": 1,
        },
        dialog.conversation_id,
    )
    offer = sim.offers["out"]
    assert offer.state == "ready" and offer.reason is None
    assert offer.round_cargo_id == "C-OWN" and offer.round_offer_id is None
    assert sim.deals == {}
    assert not any(item.envelope and item.envelope.get("type") == "round_ask" for item in sim.bus.messages.values())

    offer.state = "proposed"
    assert sim.carrier._on_propose("ТК1", {"offer_id": "out"})
    assert set(sim.deals) == {"C-OWN", "C-ASK"}
    assert sim.deals["C-OWN"].kind == "own_fleet"
    assert sim.deals["C-ASK"].kind == "carriage" and sim.deals["C-ASK"].offer_id == "out"
    assert sim.deals["C-OWN"].truck_id == sim.deals["C-ASK"].truck_id
    assert sim.deals["C-OWN"].pair_cargo_id == "C-ASK"
    assert offer.state == "agreed"
    assert sim.forwarder._on_deal_confirm("Эксп1", {"offer_id": "out", "truck_id": offer.truck_id})
    assert offer.state == "confirmed"


def test_round_rate_is_refused_when_the_complement_is_gone(engine: WorldEngine) -> None:
    """Второе плечо уже нельзя взять — отказ, и эта сделка тоже не заключается."""
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    own = _own(
        now,
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        price_rub=7_001.0,
    )
    sim.add_cargo(own)
    asked = _cargo(
        now,
        cargo_id="C-ASK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    sim.add_cargo(asked)
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=asked.cargo_id, title=asked.cargo_id)
    assert dialog is not None
    sim._on_offer(
        "ТК1",
        {
            "run": sim.engine.run_id,
            "type": "offer",
            "offer_id": "out",
            "cargo_id": asked.cargo_id,
            "forwarder_id": "Эксп1",
            "rate_rub": 14_000,
            "round": 1,
        },
        dialog.conversation_id,
    )
    own.state = "expired"
    offer = sim.offers["out"]
    offer.state = "proposed"
    assert sim.carrier._on_propose("ТК1", {"offer_id": "out"})
    assert offer.state == "declined" and offer.reason == "low_rate"
    assert sim.deals == {}


def test_direction_quote_polls_the_other_offer_and_does_not_book(engine: WorldEngine) -> None:
    """Чужое предложение переспрашивается без сделки. В ответе меньшая ставка круга."""
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    back = _cargo(
        now,
        cargo_id="C-BACK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    sim.add_cargo(back)
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=back.cargo_id, title=back.cargo_id)
    assert dialog is not None
    sim._on_offer(
        "ТК1",
        {
            "run": sim.engine.run_id,
            "type": "offer",
            "offer_id": "back",
            "cargo_id": back.cargo_id,
            "forwarder_id": "Эксп1",
            "rate_rub": 14_000,
            "round": 1,
        },
        dialog.conversation_id,
    )
    assert sim.offers["back"].state == "declined"
    asked = _cargo(
        now,
        cargo_id="C-ASK",
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    _ask(sim, asked)
    assert sim.offers["ask"].state == "sent"
    assert sim.deals == {}
    assert any(item.envelope and item.envelope.get("type") == "round_ask" for item in sim.bus.messages.values())
    assert not any(item.envelope and item.envelope.get("type") == "quote" for item in sim.bus.messages.values())

    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.counter_rate_rub == 7_001
    assert quote.round_cargo_id == "C-BACK"
    message = next(
        item.envelope for item in sim.bus.messages.values() if item.envelope and item.envelope.get("type") == "quote"
    )
    assert message["rate_rub"] == 7_001 and message["via_round"] is True
    assert sim.deals == {}


def test_direction_quote_picks_the_route_with_the_higher_result_per_truck_day(engine: WorldEngine) -> None:
    """Из двух обратных плеч берётся то, с которым маршрут целиком даёт больше на машино-день.

    Короткое плечо в Нижний приносит меньше рублей, чем длинное в Краснодар, но круг с ним вдвое
    короче. Оно выбирается, хотя с длинным ставка на этот груз была бы ниже.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    asked = _cargo(
        now,
        cargo_id="C-ASK",
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    sim.add_cargo(asked)
    short = _own(now, cargo_id="C-SHORT", origin="kzn", dest="nnov", origin_city_id=80, dest_city_id=135, price_rub=1)
    long = _own(now, cargo_id="C-LONG", origin="kzn", dest="krd", origin_city_id=80, dest_city_id=120, price_rub=1)
    sim.add_cargo(short)
    sim.add_cargo(long)
    short_km = engine.scenario.lane("kzn", "nnov").km
    long_km = engine.scenario.lane("kzn", "krd").km
    cost_short = sim._trip_cost(short, "ТК1", 0)
    cost_long = sim._trip_cost(long, "ТК1", 0)
    offer_cost = sim._trip_cost(asked, "ТК1", 0)
    assert cost_short is not None and cost_long is not None and offer_cost == 10_000
    assert short_km < long_km / 4
    short.price_rub = float(cost_short + 5_000)
    long.price_rub = float(cost_long + 6_000)
    rate_short = minimum_combined_rate(short.price_rub, offer_cost, cost_short)
    rate_long = minimum_combined_rate(long.price_rub, offer_cost, cost_long)
    # Длинное плечо приносит больше рублей и даёт меньшую ставку на этот груз.
    assert short.price_rub - cost_short < long.price_rub - cost_long
    assert rate_long < rate_short
    # Но круг с коротким плечом кончается через двое с небольшим суток, с длинным — почти через пять.
    truck = engine.trucks["ТК1-1"]
    first = plan_trip(engine, truck, asked)
    assert first is not None
    ends = {}
    for partner in (short, long):
        second = sim.carrier._second_plan(truck, first, partner)
        assert second is not None
        ends[partner.cargo_id] = (second.unload_end - now).total_seconds() / 86400
    assert ends["C-SHORT"] < 2.5 and ends["C-LONG"] > 4
    assert (short.price_rub - cost_short) / ends["C-SHORT"] > (long.price_rub - cost_long) / ends["C-LONG"] + 500

    _ask(sim, asked)
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.counter_rate_rub == rate_short
    assert quote.round_cargo_id == "C-SHORT"
    assert quote.counter_rate_rub != rate_long


def _round_asks(sim: WorldSim) -> list[dict]:
    return [
        item.envelope
        for item in sim.bus.messages.values()
        if item.envelope and item.envelope.get("type") == "round_ask"
    ]


def _offer_remembered(sim: WorldSim, cargo, offer_id: str, rate: float) -> None:
    dialog = sim.bus.start(
        forwarder_id="Эксп1",
        carrier_id="ТК1",
        cargo_id=cargo.cargo_id,
        title=cargo.cargo_id,
    )
    assert dialog is not None
    assert sim._on_offer(
        "ТК1",
        {
            "run": sim.engine.run_id,
            "type": "offer",
            "offer_id": offer_id,
            "cargo_id": cargo.cargo_id,
            "forwarder_id": "Эксп1",
            "rate_rub": rate,
            "round": 1,
        },
        dialog.conversation_id,
    )


def _two_forwarder_complements(engine: WorldEngine) -> tuple[WorldSim, object, int, int]:
    """Казань → Нижний за 8 ₽/км (ставка круга 7 253) и Казань → Москва за 5 ₽/км (6 851).

    Запрос — Москва → Казань, прямая ставка 11 200. Первое плечо выгоднее на километр, но
    круг с любым из них кончается на третьи сутки и даёт почти одно и то же на машино-день
    (в пределах шага сравнения). При близком результате выбирает меньшая ставка — второе плечо.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    short = _cargo(
        now,
        cargo_id="C-SHORT",
        origin="kzn",
        dest="nnov",
        origin_city_id=80,
        dest_city_id=135,
        price_rub=1,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=1, ceiling_rub=1),
    )
    long = _cargo(
        now,
        cargo_id="C-LONG",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=1,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=1, ceiling_rub=1),
    )
    sim.add_cargo(short)
    sim.add_cargo(long)
    short_km = engine.scenario.lane("kzn", "nnov").km
    long_km = engine.scenario.lane("kzn", "msk").km
    cost_short = sim._trip_cost(short, "ТК1", 0)
    cost_long = sim._trip_cost(long, "ТК1", 0)
    assert cost_short is not None and cost_long is not None
    rate_short = float(cost_short + 8 * short_km)
    rate_long = float(cost_long + 5 * long_km)
    assert (rate_short - cost_short) / short_km > (rate_long - cost_long) / long_km
    _offer_remembered(sim, short, "short", rate_short)
    _offer_remembered(sim, long, "long", rate_long)
    assert sim.offers["short"].state == "declined" and sim.offers["long"].state == "declined"
    assert _round_asks(sim) == [] and sim.deals == {}
    asked = _cargo(
        now,
        cargo_id="C-ASK",
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    offer_cost = sim._trip_cost(asked, "ТК1", 0)
    assert offer_cost == 10_000
    quote_short = minimum_combined_rate(rate_short, offer_cost, cost_short)
    quote_long = minimum_combined_rate(rate_long, offer_cost, cost_long)
    assert quote_short == 7_253 and quote_long == 6_851 and quote_long < quote_short
    return sim, asked, quote_short, quote_long


def test_rate_poll_asks_only_the_best_complement(engine: WorldEngine) -> None:
    """Два чужих плеча. Пока лучшее в силе, спрашивается только оно, и в ставке 6 851, не 7 253."""
    sim, asked, quote_short, quote_long = _two_forwarder_complements(engine)
    direct = sim.carrier._direct_rate_detail("ТК1", asked)
    assert direct is not None and direct["rate_rub"] == 11_200
    _ask(sim, asked)

    asks = _round_asks(sim)
    assert [item["cargo_id"] for item in asks] == ["C-LONG"]
    assert asks[0]["with_cargo_id"] == "C-ASK"
    assert sim.offers["ask"].state == "sent" and sim.deals == {}
    assert not any(item.envelope and item.envelope.get("type") == "quote" for item in sim.bus.messages.values())

    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")

    assert [item["cargo_id"] for item in _round_asks(sim)] == ["C-LONG"]
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.counter_rate_rub == quote_long == 6_851
    assert quote.round_cargo_id == "C-LONG"
    assert quote.counter_rate_rub != quote_short
    message = next(
        item.envelope for item in sim.bus.messages.values() if item.envelope and item.envelope.get("type") == "quote"
    )
    assert message["rate_rub"] == 6_851 and message["via_round"] is True
    assert sim.deals == {}
    assert not any(
        item.envelope and item.envelope.get("type") in {"propose_deal", "deal_confirm"}
        for item in sim.bus.messages.values()
    )


def test_rate_poll_asks_the_next_complement_only_after_the_better_one_is_stale(engine: WorldEngine) -> None:
    """Лучший груз уже не предлагают. Сначала спрашивают его, и только после «не в силе» — следующий.

    Вторая ставка круга — 7 253. Пока идут вопросы, сделок нет.
    """
    sim, asked, quote_short, _quote_long = _two_forwarder_complements(engine)
    sim.offers["long"].state = "released"
    _ask(sim, asked)

    assert [item["cargo_id"] for item in _round_asks(sim)] == ["C-LONG"]
    assert sim.offers["ask"].state == "sent" and sim.deals == {}

    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")

    assert [item["cargo_id"] for item in _round_asks(sim)] == ["C-LONG", "C-SHORT"]
    answers = [
        item.envelope
        for item in sim.bus.messages.values()
        if item.envelope and item.envelope.get("type") == "round_answer"
    ]
    assert len(answers) == 1 and answers[0]["valid"] is False and answers[0]["cargo_id"] == "C-LONG"
    assert sim.offers["ask"].state == "sent"
    assert not any(item.envelope and item.envelope.get("type") == "quote" for item in sim.bus.messages.values())
    assert sim.deals == {}

    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")

    assert [item["cargo_id"] for item in _round_asks(sim)] == ["C-LONG", "C-SHORT"]
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.counter_rate_rub == quote_short == 7_253
    assert quote.round_cargo_id == "C-SHORT"
    assert sim.deals == {}
    assert not any(
        item.envelope and item.envelope.get("type") in {"propose_deal", "deal_confirm"}
        for item in sim.bus.messages.values()
    )


def test_ask_price_is_remembered_without_inventing_a_rate(engine: WorldEngine) -> None:
    """Запрос цены запоминает груз и экспедитора. Ставки нет — круг её не выдумывает.

    Обратный запрос видит этот груз и один раз спрашивает «ещё в силе?». Переговоров по
    грузу у экспедитора здесь нет, поэтому ответ без числа. Он не становится плечом:
    называется прямая ставка. Свой груз пару по пустой ставке не закрывает.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    back = _cargo(
        now,
        cargo_id="C-BACK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    _ask(sim, back, "back")

    remembered = sim.carrier.memory["ТК1"]["C-BACK"]
    assert (remembered.cargo_id, remembered.forwarder_id, remembered.offer_id, remembered.rate_rub) == (
        "C-BACK",
        "Эксп1",
        "back",
        None,
    )
    assert "C-BACK" not in sim.carrier.memory.get("ТК2", {})
    assert _round_asks(sim) == []
    back_direct = sim.carrier._direct_rate_detail("ТК1", sim.cargos["C-BACK"])
    assert back_direct is not None
    assert sim.offers["back"].state == "quoted"
    assert sim.offers["back"].counter_rate_rub == int(back_direct["rate_rub"])
    assert sim.offers["back"].round_cargo_id is None

    asked = _cargo(
        now,
        cargo_id="C-ASK",
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    _ask(sim, asked, "ask")
    polls = _round_asks(sim)
    assert [item["cargo_id"] for item in polls] == ["C-BACK"]
    assert polls[0]["with_cargo_id"] == "C-ASK"
    assert sim.offers["ask"].state == "sent" and sim.offers["ask"].counter_rate_rub is None

    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")

    answers = [
        item.envelope
        for item in sim.bus.messages.values()
        if item.envelope and item.envelope.get("type") == "round_answer"
    ]
    assert len(answers) == 1 and answers[0]["valid"] is True and "rate_rub" not in answers[0]
    assert answers[0]["cargo_id"] == "C-BACK"
    assert [item["cargo_id"] for item in _round_asks(sim)] == ["C-BACK"]
    direct = sim.carrier._direct_rate_detail("ТК1", sim.cargos["C-ASK"])
    assert direct is not None
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.counter_rate_rub == int(direct["rate_rub"])
    assert quote.round_cargo_id is None
    assert sim.carrier.memory["ТК1"]["C-BACK"].rate_rub is None
    assert sim.deals == {}

    own = _own(now, origin="msk", dest="kzn", origin_city_id=3611, dest_city_id=80)
    sim.add_cargo(own)
    assert (
        sim.carrier._best_memory_pair(
            "ТК1",
            own,
            float(own.price_rub or 0),
            kind="own_fleet",
            customer="ТК1",
            offer_id=None,
        )
        is None
    )
    assert sim.carrier._ask_leg(
        "ТК1", own, float(own.price_rub or 0), kind="own_fleet", customer="ТК1", offer_id=None,
    ) is False
    assert [item["cargo_id"] for item in _round_asks(sim)] == ["C-BACK"]

    assert sim._on_offer(
        "ТК1",
        {
            "run": sim.engine.run_id,
            "type": "offer",
            "offer_id": "back-priced",
            "cargo_id": "C-BACK",
            "forwarder_id": "Эксп1",
            "rate_rub": 12_000,
            "round": 2,
        },
        sim.offers["back"].conversation_id,
    )
    stored = sim.carrier.memory["ТК1"]["C-BACK"]
    assert stored.rate_rub == 12_000 and stored.offer_id == "back-priced" and stored.forwarder_id == "Эксп1"


def test_visible_shared_lot_is_not_reasked_unseen_request_still_is(engine: WorldEngine) -> None:
    """Видимый общий лот без ставки экспедитора не порождает переспрос.

    Невидимый чужой запрос без ставки по-прежнему переспрашивается один раз.
    Цена лота ставкой экспедитора не становится. Нет цены — ноль не подставляется.
    """
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    now = engine.clock.now
    lot = _cargo(
        now,
        cargo_id="C-LOT",
        owner_company_id=None,
        visibility=("ТК1", "Эксп1"),
        shared=True,
        channel="shared",
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        price_rub=7_001.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=7_001, ceiling_rub=7_001),
    )
    bare = _cargo(
        now,
        cargo_id="C-BARE",
        owner_company_id=None,
        visibility=("ТК1", "Эксп1"),
        shared=True,
        channel="shared",
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        price_rub=None,
        ladder=None,
    )
    hidden = _cargo(
        now,
        cargo_id="C-HIDDEN",
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    asked = _cargo(
        now,
        cargo_id="C-ASK",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
        price_rub=20_000.0,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=20_000, ceiling_rub=20_000),
    )
    sim.add_cargo(asked)
    lot_cost = sim._trip_cost(lot, "ТК1", 0)
    ask_cost = sim._trip_cost(asked, "ТК1", 0)
    assert lot_cost == 10_000 and ask_cost == 10_000
    if_lot_price_were_the_rate = minimum_combined_rate(7_001, ask_cost, lot_cost)
    direct = sim.carrier._direct_rate_detail("ТК1", asked)
    assert direct is not None and if_lot_price_were_the_rate < int(direct["rate_rub"])

    _ask(sim, lot, "lot")
    _ask(sim, bare, "bare")
    _ask(sim, hidden, "hidden")
    assert _round_asks(sim) == []
    for cargo_id in ("C-LOT", "C-BARE", "C-HIDDEN"):
        assert sim.carrier.memory["ТК1"][cargo_id].rate_rub is None

    _ask(sim, asked, "ask")
    polls = _round_asks(sim)
    assert [item["cargo_id"] for item in polls] == ["C-HIDDEN"]
    assert polls[0]["with_cargo_id"] == "C-ASK"
    assert sim.offers["ask"].state == "sent"
    assert sim.carrier.memory["ТК1"]["C-LOT"].rate_rub is None
    assert sim.carrier.memory["ТК1"]["C-BARE"].rate_rub is None

    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")

    assert [item["cargo_id"] for item in _round_asks(sim)] == ["C-HIDDEN"]
    quote = sim.offers["ask"]
    assert quote.state == "quoted" and quote.counter_rate_rub == int(direct["rate_rub"])
    assert quote.counter_rate_rub != if_lot_price_were_the_rate
    assert quote.round_cargo_id is None
    assert sim.carrier.memory["ТК1"]["C-LOT"].rate_rub is None
    assert sim.carrier.memory["ТК1"]["C-BARE"].rate_rub is None
    assert sim.deals == {}
