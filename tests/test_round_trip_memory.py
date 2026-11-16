"""Память ставок экспедитора и закрытие пары «в круг» только после подтверждения."""

from __future__ import annotations

from datetime import timedelta

import pytest

from test_carrier_algorithm import _relink, _use
from test_phase1_sim import _cargo, _offer
from tksim.agents.rules import combined_margin_clears, minimum_combined_rate, minimum_rate
from tksim.algorithm import default_document
from tksim.bus.envelope import PREFIX
from tksim.cargo.ladder import Ladder
from tksim.rates.provider import GapRateProvider
from tksim.scenario import Scenario
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.sim.types import Offer, _money
from tksim.web.company import build_company
from tksim.web.feed import cargo_card
from tksim.web.snapshot import build_snapshot
from tksim.world.engine import Binding, WorldEngine

# Два плеча по 10 000 ₽. Ровно 5 % — 10 500 + 10 500, пара не проходит. Рубль сверху уже проходит.
AT_THRESHOLD = 10_500
CLEARS = 10_501


def _flat(now, **overrides):
    price = float(overrides.pop("price_rub", 10_000))
    return _cargo(
        now,
        price_rub=price,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=price, ceiling_rub=price),
        **overrides,
    )


def _back(now, **overrides):
    overrides.setdefault("cargo_id", "C-BACK")
    overrides.setdefault("origin", "kzn")
    overrides.setdefault("dest", "msk")
    overrides.setdefault("origin_city_id", 80)
    overrides.setdefault("dest_city_id", 3611)
    return _flat(now, **overrides)


def _out(now, **overrides):
    return _flat(now, cargo_id="C-OUT", **overrides)


def _sim(engine: WorldEngine) -> WorldSim:
    return WorldSim(engine, GapRateProvider(), seed=3)


def _envelopes(sim: WorldSim, kind: str) -> list[dict]:
    return [
        message.envelope
        for message in sim.bus.messages.values()
        if message.envelope and message.envelope.get("type") == kind
    ]


def _human(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.startswith(PREFIX))


def _thread(sim: WorldSim, conversation_id: str | None) -> list:
    if not conversation_id:
        return []
    return [message for message in sim.bus.messages_in(conversation_id) if message.envelope]


def _assert_pair_close(sim: WorldSim, offer_id: str, rate: float) -> None:
    """Хвост диалога после «в силе»: ТК предлагает, экспедитор подтверждает, затем «Рейс назначен»."""
    offer = sim.offers[offer_id]
    messages = _thread(sim, offer.conversation_id)
    assert [message.envelope["type"] for message in messages][-3:] == ["propose_deal", "deal_confirm", "scheduled"]
    propose, confirm, scheduled = messages[-3:]
    deal = sim.deals[offer.cargo_id]
    assert _human(propose.text) == f"Предлагаю заключить сделку по ставке {_money(rate)} ₽."
    assert propose.sender == offer.carrier_id and propose.recipient == offer.forwarder_id
    assert propose.envelope["rate_rub"] == int(rate) and propose.envelope["truck_id"] == deal.truck_id
    assert _human(confirm.text) == "Подтверждаю перевозку."
    assert confirm.sender == offer.forwarder_id and confirm.recipient == offer.carrier_id
    assert confirm.envelope["truck_id"] == deal.truck_id
    assert _human(scheduled.text) == f"Рейс назначен, сделка {deal.deal_id}."
    assert scheduled.sender == offer.forwarder_id and scheduled.envelope["deal_id"] == deal.deal_id
    assert confirm.sim_at is not None and scheduled.sim_at is not None
    assert confirm.sim_at <= deal.created_at == scheduled.sim_at
    assert offer.conversation_id is not None
    assert not sim.bus.conversations[offer.conversation_id].open


def _offer_to(sim: WorldSim, cargo, offer_id: str, carrier_id: str, rate: float) -> None:
    sim.add_cargo(cargo)
    dialog = sim.bus.start(
        forwarder_id="Эксп1",
        carrier_id=carrier_id,
        cargo_id=cargo.cargo_id,
        title=cargo.cargo_id,
    )
    assert dialog is not None
    sim._on_offer(carrier_id, _offer(cargo, offer_id, carrier_id, rate), dialog.conversation_id)


def _answer(sim: WorldSim, carrier_id: str = "ТК1") -> None:
    sim._forwarder_inbox("Эксп1")
    sim._read_inbox(carrier_id)


def _propose(sim: WorldSim, offer_id: str) -> None:
    """Экспедитор предлагает сделку по уже названной ставке круга."""
    offer = sim.offers[offer_id]
    offer.state = "proposed"
    assert sim.carrier._on_propose(offer.carrier_id, {"offer_id": offer_id})


def _scheduled(sim: WorldSim, offer_id: str) -> None:
    offer = sim.offers[offer_id]
    assert sim.forwarder._on_deal_confirm(
        offer.forwarder_id, {"offer_id": offer_id, "truck_id": offer.truck_id}
    )


def test_memory_stores_the_offer_and_rate_per_carrier(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    back = _back(now)
    _offer_to(sim, back, "back", "ТК1", 9_000)

    remembered = sim.carrier.memory["ТК1"]["C-BACK"]
    assert (remembered.offer_id, remembered.rate_rub, remembered.forwarder_id) == ("back", 9_000, "Эксп1")
    assert "C-BACK" not in sim.carrier.memory.get("ТК2", {})

    _offer_to(sim, back, "back-2", "ТК1", 9_400)
    assert sim.carrier.memory["ТК1"]["C-BACK"].rate_rub == 9_400
    assert sim.carrier.memory["ТК1"]["C-BACK"].offer_id == "back-2"
    _offer_to(sim, back, "other", "ТК2", 9_100)
    assert sim.carrier.memory["ТК2"]["C-BACK"].rate_rub == 9_100
    assert sim.carrier.memory["ТК1"]["C-BACK"].rate_rub == 9_400


def test_pair_below_or_at_the_threshold_is_refused(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", AT_THRESHOLD)
    _offer_to(sim, _out(now), "out", "ТК1", AT_THRESHOLD)
    assert _envelopes(sim, "round_ask")
    assert sim.deals == {}
    _answer(sim)

    assert sim.deals == {}
    assert sim.offers["out"].state == "declined" and sim.offers["out"].reason == "low_rate"
    loaded = sim._trip_cost(sim.cargos["C-OUT"], "ТК1", 0)
    assert loaded == 10_000
    assert not combined_margin_clears(AT_THRESHOLD, AT_THRESHOLD, loaded, loaded)
    # Чужое плечо могло снизить ставку, поэтому его переспросили. Названная ставка круга
    # всё равно выше предложения, сделок нет.
    decline = next(item for item in _envelopes(sim, "decline") if item.get("offer_id") == "out")
    assert decline["via_round"] is True
    assert decline["min_rate_rub"] == minimum_combined_rate(AT_THRESHOLD, loaded, loaded)


def test_pair_above_threshold_asks_and_closes_both_only_while_the_offer_is_valid(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    assert sim.offers["back"].state == "declined"
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    assert _envelopes(sim, "round_ask")
    assert sim.deals == {}

    _answer(sim)

    answer = _envelopes(sim, "round_answer")
    assert answer and answer[0]["valid"] is True and answer[0]["rate_rub"] == CLEARS
    assert sim.deals == {}
    assert sim.offers["out"].state == "sent" and sim.offers["out"].round_cargo_id == "C-BACK"
    assert sim.offers["out"].round_offer_id == "back"

    _propose(sim, "out")
    assert set(sim.deals) == {"C-OUT", "C-BACK"}
    assert sim.offers["back"].state == "confirmed"
    assert sim.offers["out"].state == "agreed"
    _scheduled(sim, "out")
    outbound = sim.deals["C-OUT"]
    back = sim.deals["C-BACK"]
    assert outbound.truck_id == back.truck_id
    assert outbound.pair_cargo_id == "C-BACK" and outbound.pair_deal_id == back.deal_id
    assert back.pair_cargo_id == "C-OUT" and back.pair_deal_id == outbound.deal_id
    assert sim.offers["out"].state == "confirmed" and sim.offers["back"].state == "confirmed"
    assert sim.plans["C-BACK"].deadhead_km == 0
    assert {item["type"] for item in _envelopes(sim, "scheduled")}


def test_valid_answer_proposes_and_confirms_both_legs_before_booking(engine: WorldEngine) -> None:
    """После «груз в силе» оба диалога предлагают сделку и подтверждают её, и только потом рейс назначен.

    Ставка в предложении — та, что экспедитор назвал в ответе, даже если в памяти лежала другая.
    """
    sim = _sim(engine)
    now = engine.clock.now
    answered = CLEARS + 500
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    sim.offers["back"].rate_rub = answered
    assert sim.carrier.memory["ТК1"]["C-BACK"].rate_rub == CLEARS
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    _answer(sim)
    assert sim.deals == {}
    calls = {"n": 0}
    original = sim._try_commit_many

    def wrapped(plan, **kwargs):
        kinds = [message.envelope["type"] for message in _thread(sim, sim.offers["back"].conversation_id)]
        assert kinds[-2:] == ["propose_deal", "deal_confirm"]
        assert "scheduled" not in kinds
        if calls["n"] == 0:
            assert sim.deals == {}
        calls["n"] += 1
        return original(plan, **kwargs)

    sim._try_commit_many = wrapped
    _propose(sim, "out")

    assert calls["n"] == 1
    assert set(sim.deals) == {"C-OUT", "C-BACK"}
    assert sim.deals["C-OUT"].carrier_rate_rub == CLEARS
    assert sim.deals["C-BACK"].carrier_rate_rub == answered
    assert sim.offers["out"].state == "agreed"
    _scheduled(sim, "out")
    assert sim.offers["out"].state == "confirmed"
    _assert_pair_close(sim, "back", answered)
    back = _thread(sim, sim.offers["back"].conversation_id)
    kinds = [message.envelope["type"] for message in back]
    assert kinds[kinds.index("round_answer") + 1 :] == ["propose_deal", "deal_confirm", "scheduled"]
    answer = next(message for message in back if message.envelope["type"] == "round_answer")
    assert _human(answer.text) == f"Да, груз C-BACK в силе, ставка {_money(answered)} ₽."


def test_stale_offer_does_not_close_the_pair(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    sim.offers["back"].state = "released"
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    assert _envelopes(sim, "round_ask")
    _answer(sim)

    answer = _envelopes(sim, "round_answer")
    assert answer and answer[0]["valid"] is False
    assert sim.deals == {}
    assert _envelopes(sim, "propose_deal") == [] and _envelopes(sim, "deal_confirm") == []
    assert sim.offers["out"].state == "declined" and sim.offers["out"].reason == "low_rate"


def test_answered_rate_below_the_pair_threshold_keeps_the_single_trip_path(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    sim.offers["back"].rate_rub = 9_000
    assert sim.carrier.memory["ТК1"]["C-BACK"].rate_rub == CLEARS
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    assert _envelopes(sim, "round_ask")
    _answer(sim)

    answer = _envelopes(sim, "round_answer")
    assert answer and answer[0]["valid"] is True and answer[0]["rate_rub"] == 9_000
    assert sim.deals == {}
    assert _envelopes(sim, "propose_deal") == [] and _envelopes(sim, "deal_confirm") == []
    assert sim.offers["out"].state == "declined" and sim.offers["out"].reason == "low_rate"


def test_closed_loading_deadline_does_not_ask(engine: WorldEngine) -> None:
    """Обратка с коротким сроком снятия: после первого плеча уже не успеть — круг не спрашивают."""
    from dataclasses import replace

    engine.scenario = replace(engine.scenario, cargo=replace(engine.scenario.cargo, expire_days=1))
    sim = _sim(engine)
    now = engine.clock.now
    # 1 рабочий сутки: msk↔kzn дольше, второе плечо после первого не успевает.
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    _answer(sim)

    assert _envelopes(sim, "round_ask") == []
    assert sim.deals == {}
    assert sim.offers["out"].reason == "low_rate"


def test_empty_reposition_keeps_a_thin_pair_under_the_threshold(engine: WorldEngine) -> None:
    """Обратка не из города выгрузки. Два гружёных по 10 000 ₽ на этих ставках прошли бы, порожний — нет.

    Считаются оба порядка. Ростов далеко и от Москвы, и от Казани, поэтому ни «сначала новый»,
    ни «сначала запомненный» порог не берут.
    """
    sim = _sim(engine)
    now = engine.clock.now
    back = _back(now, origin="rnd", origin_city_id=200)
    _offer_to(sim, back, "back", "ТК1", CLEARS)
    outbound = _out(now)
    loaded_out = sim._trip_cost(outbound, "ТК1", 0)
    loaded_back = sim._cost(back, "ТК1")
    assert loaded_out == 10_000 and loaded_back is not None
    assert combined_margin_clears(CLEARS, CLEARS, loaded_out, loaded_out)
    empty_after_out = sim._empty_cost("ТК1", sim._empty_km("kzn", "rnd"))
    empty_before_back = sim._empty_cost("ТК1", sim._empty_km("msk", "rnd"))
    assert empty_after_out is not None and empty_before_back is not None
    assert not combined_margin_clears(CLEARS, CLEARS, loaded_out, loaded_back + empty_after_out)
    assert not combined_margin_clears(CLEARS, CLEARS, loaded_back + empty_before_back, loaded_out)
    _offer_to(sim, outbound, "out", "ТК1", CLEARS)
    _answer(sim)

    assert _envelopes(sim, "round_ask") == []
    assert "C-OUT" not in sim.deals and "C-BACK" not in sim.deals


def test_direct_customer_cargo_asks_and_closes_the_remembered_offer(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    own = _flat(
        now,
        cargo_id="C-OWN",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=CLEARS,
    )
    sim.add_cargo(own)
    assert sim._own_and_shared()
    assert _envelopes(sim, "round_ask") and sim.deals == {}
    _answer(sim)

    assert set(sim.deals) == {"C-OWN", "C-BACK"}
    assert sim.deals["C-OWN"].kind == "own_fleet"
    assert sim.deals["C-BACK"].kind == "carriage"
    assert sim.deals["C-OWN"].truck_id == sim.deals["C-BACK"].truck_id
    assert sim.deals["C-OWN"].pair_cargo_id == "C-BACK"
    assert sim.deals["C-BACK"].pair_deal_id == sim.deals["C-OWN"].deal_id
    back = _thread(sim, sim.offers["back"].conversation_id)
    kinds = [message.envelope["type"] for message in back]
    assert kinds[kinds.index("round_answer") + 1 :] == ["propose_deal", "deal_confirm", "scheduled"]
    _assert_pair_close(sim, "back", CLEARS)
    assert not any(
        message.envelope and message.envelope.get("cargo_id") == "C-OWN" for message in sim.bus.messages.values()
    )


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("incoming_offer", [False, True])
def test_own_pair_waits_for_refreshed_rate_before_booking(
    engine: WorldEngine, shared: bool, incoming_offer: bool,
) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", 14_000)
    sim.carrier._answered[("ТК1", "back")] = (True, 14_000)
    sim.carrier._rate_at[("ТК1", "back")] = now - timedelta(hours=2)
    own = _flat(
        now,
        cargo_id="C-OWN",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        price_rub=20_000,
        shared=shared,
    )
    sim.add_cargo(own)

    if incoming_offer:
        # Новое предложение запускает короткий проход своего груза до обычного хода ТК.
        _offer_to(sim, _flat(now, cargo_id="C-OTHER"), "other", "ТК1", 1)
    else:
        sim._own_and_shared()
    assert len(_envelopes(sim, "round_ask")) == 1
    assert sim.carrier._cargo_on_refresh_hold("ТК1", "C-OWN")
    assert sim.deals == {}
    assert _envelopes(sim, "propose_deal") == []

    # До ответа ни повторный проход, ни ход времени не превращают первое плечо в одиночный рейс.
    sim._own_and_shared()
    engine.clock.jump_to(now + timedelta(minutes=1))
    sim._own_and_shared()
    assert len(_envelopes(sim, "round_ask")) == 1
    assert sim.deals == {}

    sim.offers["back"].rate_rub = 15_000
    _answer(sim)
    assert sim.deals == {}
    assert sim._own_and_shared()

    assert set(sim.deals) == {"C-OWN", "C-BACK"}
    outbound, back = sim.deals["C-OWN"], sim.deals["C-BACK"]
    assert outbound.truck_id == back.truck_id
    assert outbound.pair_cargo_id == back.cargo_id and back.pair_cargo_id == outbound.cargo_id
    assert outbound.pair_deal_id == back.deal_id and back.pair_deal_id == outbound.deal_id
    assert back.carrier_rate_rub == 15_000
    assert len(_envelopes(sim, "round_ask")) == 1
    _assert_pair_close(sim, "back", 15_000)


def test_deferred_offer_keeps_waiting_when_pair_rate_needs_refresh(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", 14_000)
    sim.carrier._answered[("ТК1", "back")] = (True, 14_000)
    sim.carrier._rate_at[("ТК1", "back")] = now - timedelta(hours=2)
    cargo = _out(now, price_rub=20_000)
    sim.add_cargo(cargo)
    dialog = sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id=cargo.cargo_id, title=cargo.cargo_id)
    assert dialog is not None
    sim.offers["out"] = Offer(
        "out", cargo.cargo_id, "Эксп1", "ТК1", 1, 20_000, "sent", conversation_id=dialog.conversation_id
    )
    sim.carrier._defer_offer("out")

    sim._read_inbox("ТК1")
    assert len(_envelopes(sim, "round_ask")) == 1
    assert sim.deals == {}
    assert sim.carrier._waiting_offers == ["out"]

    _answer(sim)
    assert sim.carrier._waiting_offers == []
    assert set(sim.deals) == {"C-OUT", "C-BACK"}
    assert sim.deals["C-OUT"].pair_cargo_id == "C-BACK"
    _assert_pair_close(sim, "back", 14_000)


@pytest.mark.parametrize("limited_company", ["ТК1", "Эксп1"])
def test_failed_refresh_does_not_hold_pair_and_retries_after_dialog_slot_opens(
    engine: WorldEngine, limited_company: str,
) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", 14_000)
    sim.carrier._answered[("ТК1", "back")] = (True, 14_000)
    sim.carrier._rate_at[("ТК1", "back")] = now - timedelta(hours=2)
    sim.bus.close(sim.offers["back"].conversation_id or "")
    own = _flat(now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",), price_rub=CLEARS)
    sim.add_cargo(own)
    fillers = [
        sim.bus.start(
            forwarder_id="Эксп1" if limited_company == "Эксп1" else "Эксп2",
            carrier_id="ТК1" if limited_company == "ТК1" else "ТК2",
            cargo_id=f"C-FILL-{index}",
            title="ETK",
        )
        for index in range(sim.bus.dialog_limit)
    ]
    assert all(fillers)
    assert sim.bus.open_count(limited_company) == sim.bus.dialog_limit

    sim._own_and_shared()
    assert _envelopes(sim, "round_ask") == []
    assert sim.carrier._refresh == {} and sim.carrier._refresh_hold == {}
    assert sim.deals == {}

    first = fillers[0]
    assert first is not None
    sim.bus.close(first.conversation_id)
    engine.clock.jump_to(now + timedelta(minutes=1))
    sim._own_and_shared()
    assert len(_envelopes(sim, "round_ask")) == 1
    assert sim.carrier._cargo_on_refresh_hold("ТК1", "C-OWN")
    assert sim.deals == {}

    _answer(sim)
    sim._own_and_shared()
    assert set(sim.deals) == {"C-OWN", "C-BACK"}
    assert sim.carrier._refresh == {} and sim.carrier._refresh_hold == {}
    assert sim.deals["C-OWN"].pair_cargo_id == "C-BACK"


def test_same_tick_offer_does_not_solo_own_cargo_waiting_for_a_fresh_rate(engine: WorldEngine) -> None:
    """Дешёвое чужое предложение проходит схему своего груза и не увозит его, пока ждём свежую ставку."""
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", 14_000)
    sim.carrier._answered[("ТК1", "back")] = (True, 14_000.0)
    sim.carrier._rate_at[("ТК1", "back")] = now - timedelta(hours=2)
    sim.add_cargo(_flat(now, cargo_id="C-OWN", owner_company_id="ТК1", visibility=("ТК1",), price_rub=20_000))

    _offer_to(sim, _flat(now, cargo_id="C-CHEAP", price_rub=1), "cheap", "ТК1", 1)

    assert "C-OWN" not in sim.deals
    assert "C-BACK" not in sim.deals
    assert sim.carrier._cargo_on_refresh_hold("ТК1", "C-OWN")
    assert ("ТК1", "back") in sim.carrier._refresh.values()
    assert [envelope.get("offer_id") for envelope in _envelopes(sim, "round_ask")] == ["back"]


def test_feed_and_company_payloads_include_the_pair_link(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    _answer(sim)
    _propose(sim, "out")
    _scheduled(sim, "out")

    card = cargo_card(sim, "C-OUT", [])
    assert card is not None
    assert card["deal"]["pair_cargo_id"] == "C-BACK"
    assert card["deal"]["pair_deal_id"] == sim.deals["C-BACK"].deal_id
    assert card["trip"]["pair_cargo_id"] == "C-BACK"
    assert card["trip"]["pair_deal_id"] == sim.deals["C-BACK"].deal_id

    snap = build_snapshot(sim, pulse=None)
    deal = next(row for row in snap["deals"] if row["cargo_id"] == "C-OUT")
    trip = next(row for row in snap["trips"] if row["cargo_id"] == "C-OUT")
    assert deal["pair_cargo_id"] == "C-BACK" and deal["pair_deal_id"] == sim.deals["C-BACK"].deal_id
    assert trip["pair_cargo_id"] == "C-BACK" and trip["pair_deal_id"] == sim.deals["C-BACK"].deal_id

    company = build_company(sim, "ТК1")
    assert company is not None
    row = next(item for item in company["deals"] if item["cargo_id"] == "C-OUT")
    assert row["pair_cargo_id"] == "C-BACK" and row["pair_deal_id"] == sim.deals["C-BACK"].deal_id
    company_trip = next(item for item in company["trips"] if item["cargo_id"] == "C-BACK")
    assert company_trip["pair_cargo_id"] == "C-OUT"

    # «Парк» на главной: оба плеча на одной машине, с одной рамкой круга на двоих.
    fleet = snap["stats"]["fleet"]["trucks"]
    legs = {trip["cargo_id"]: trip for truck in fleet for trip in truck["trips"]}
    out_plan, back_plan = sim.plans["C-OUT"], sim.plans["C-BACK"]
    assert legs["C-OUT"]["pair_cargo_id"] == "C-BACK" and legs["C-BACK"]["pair_cargo_id"] == "C-OUT"
    for leg in (legs["C-OUT"], legs["C-BACK"]):
        assert leg["round_from"] == min(out_plan.depart_at, back_plan.depart_at).isoformat()
        assert leg["round_to"] == max(out_plan.unload_end, back_plan.unload_end).isoformat()
    owner = [truck["id"] for truck in fleet if {"C-OUT", "C-BACK"} <= {trip["cargo_id"] for trip in truck["trips"]}]
    assert owner == [out_plan.truck_id]


def test_leg_of_a_closed_round_does_not_open_a_second_round(engine: WorldEngine) -> None:
    """Груз входит только в один круг: взятая пара не становится плечом ещё одной."""
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    _answer(sim)
    _propose(sim, "out")
    _scheduled(sim, "out")
    assert sim.deals["C-OUT"].pair_cargo_id == "C-BACK" and sim.deals["C-BACK"].pair_cargo_id == "C-OUT"

    # Первое плечо доставлено, второе ещё в рейсе — как в «Парке»: место под третий рейс открылось.
    truck = engine.trucks[sim.plans["C-OUT"].truck_id]
    first, last = sorted(truck.bindings, key=lambda binding: binding.end)
    engine.clock.jump_to(first.end + timedelta(minutes=1))
    now = engine.clock.now
    assert last.end > now
    third = _flat(now, cargo_id="C-THIRD", origin=last.dest, dest=last.origin)
    sim.add_cargo(third)
    plan = plan_trip(engine, truck, third)
    assert plan is not None
    assert sim.carrier._partner_quotes("ТК1", third, plan) == []
    assert sim.carrier._booked_round_options("ТК1", third) == []
    assert sim.carrier.dependent_pair_cargo("ТК1", third, 1.0, plan, negotiate=False) is None

    # Даже прямая попытка связать третий груз пару не ломает.
    assert sim._try_commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None) is None
    sim._link_pair("C-THIRD", last.cargo_id)
    assert sim.deals["C-THIRD"].pair_cargo_id is None
    assert sim.deals["C-OUT"].pair_cargo_id == "C-BACK" and sim.deals["C-BACK"].pair_cargo_id == "C-OUT"
    fleet = build_snapshot(sim, pulse=None)["stats"]["fleet"]["trucks"]
    legs = {trip["cargo_id"]: trip for row in fleet for trip in row["trips"]}
    assert legs["C-THIRD"]["pair_cargo_id"] is None


def _missed_pickup(cargo, now) -> None:
    """Срок снятия уже прошёл. Окна погрузки больше нет: край считает ``created_at``."""
    cargo.created_at = now - timedelta(days=30)


def _occupy(sim: WorldSim, truck_id: str, now) -> None:
    """Два будущих рейса: слот круга закрыт, аудит по текущему моменту чистый."""
    truck = sim.engine.trucks[truck_id]
    first = now + timedelta(days=1)
    second = now + timedelta(days=11)
    third = now + timedelta(days=21)
    truck.bindings.append(Binding(f"HOLD-{truck_id}-1", truck.city, truck.city, first, second))
    truck.bindings.append(Binding(f"HOLD-{truck_id}-2", truck.city, truck.city, second, third))


def test_busy_named_truck_still_proposes_after_valid_answer(engine: WorldEngine) -> None:
    """Машина из вопроса уже занята, но ставка пары проходит на другой машине этой ТК.

    После «груз в силе» в обоих диалогах есть предложение сделки, а не тишина.
    """
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    _answer(sim)
    assert sim.deals == {}
    leg = sim.carrier._executable_round(sim.offers["out"])
    assert leg is not None
    named = leg[0].truck_id
    assert len(sim._company_trucks("ТК1")) > 1
    _occupy(sim, named, now)
    _propose(sim, "out")
    _scheduled(sim, "out")

    assert set(sim.deals) == {"C-OUT", "C-BACK"}
    assert sim.deals["C-OUT"].truck_id == sim.deals["C-BACK"].truck_id != named
    assert sim.offers["out"].state == "confirmed"
    _assert_pair_close(sim, "back", CLEARS)
    back = _thread(sim, sim.offers["back"].conversation_id)
    kinds = [message.envelope["type"] for message in back]
    assert kinds[kinds.index("round_answer") + 1 :] == ["propose_deal", "deal_confirm", "scheduled"]


def test_rate_poll_does_not_close_a_deal_when_the_pair_is_gone(engine: WorldEngine) -> None:
    """Опрос ставки не заключает сделку, даже если к ответу пара уже не собирается.

    Новое плечо опоздало. Подтверждённая ставка второго груза сама по себе сделку не открывает.
    """
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    assert _envelopes(sim, "round_ask")
    back_cargo = sim.cargos["C-BACK"]
    deadhead = sim._empty_km("msk", "kzn")
    cost = sim._trip_cost(back_cargo, "ТК1", deadhead)
    assert cost is not None and deadhead > 0
    sim.offers["back"].rate_rub = float(minimum_rate(cost, 4))
    _missed_pickup(sim.cargos["C-OUT"], now)
    _answer(sim)

    assert sim.deals == {}
    assert _envelopes(sim, "propose_deal") == [] and _envelopes(sim, "deal_confirm") == []
    assert sim.offers["out"].state == "declined" and sim.offers["out"].reason == "late"
    assert sim.offers["back"].state == "declined"
    assert len(_envelopes(sim, "round_ask")) == 1


def test_rate_poll_does_not_book_a_released_complement(engine: WorldEngine) -> None:
    """Ответ «уже не предлагаю» не открывает сделку по опрошенному грузу."""
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    back_cargo = sim.cargos["C-BACK"]
    cost = sim._trip_cost(back_cargo, "ТК1", sim._empty_km("msk", "kzn"))
    assert cost is not None
    sim.offers["back"].rate_rub = float(minimum_rate(cost, 4))
    _missed_pickup(sim.cargos["C-OUT"], now)
    sim._forwarder_inbox("Эксп1")
    offer = sim.offers["back"]
    offer.state = "released"
    assert offer.conversation_id is not None
    sim.bus.close(offer.conversation_id)
    sim._read_inbox("ТК1")

    assert sim.deals == {}
    assert _envelopes(sim, "propose_deal") == [] and _envelopes(sim, "deal_confirm") == []
    assert sim.offers["out"].state == "declined" and sim.offers["out"].reason == "late"
    assert sim.offers["back"].state == "released"


def test_confirmed_forwarder_is_not_asked_again(engine: WorldEngine) -> None:
    """Экспедитор уже подтвердил ставку. Следующее плечо закрывает пару без второго вопроса."""
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    _missed_pickup(sim.cargos["C-OUT"], now)
    _answer(sim)

    assert sim.deals == {}
    assert len(_envelopes(sim, "round_ask")) == 1
    _offer_to(sim, _flat(now, cargo_id="C-OUT2"), "out2", "ТК1", CLEARS)

    assert len(_envelopes(sim, "round_ask")) == 1
    assert sim.deals == {}
    assert sim.offers["out2"].round_cargo_id == "C-BACK"
    _propose(sim, "out2")
    _scheduled(sim, "out2")
    assert set(sim.deals) == {"C-OUT2", "C-BACK"}
    assert sim.deals["C-BACK"].carrier_rate_rub == CLEARS
    back = _thread(sim, sim.offers["back"].conversation_id)
    kinds = [message.envelope["type"] for message in back]
    assert kinds.count("round_ask") == 1
    assert kinds[kinds.index("round_answer") + 1 :] == ["propose_deal", "deal_confirm", "scheduled"]
    _assert_pair_close(sim, "back", CLEARS)
    assert sim.offers["out2"].state == "confirmed"


def test_changed_rate_is_asked_again(engine: WorldEngine) -> None:
    """Другая ставка того же запроса — повод спросить снова, старое подтверждение её не подменяет."""
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    _missed_pickup(sim.cargos["C-OUT"], now)
    _answer(sim)
    assert sim.deals == {} and len(_envelopes(sim, "round_ask")) == 1

    sim.offers["back"].rate_rub = CLEARS + 1000
    _offer_to(sim, _flat(now, cargo_id="C-OUT2"), "out2", "ТК1", CLEARS)

    assert len(_envelopes(sim, "round_ask")) == 2
    assert sim.deals == {}


def test_same_seed_closes_the_same_pair(scenario: Scenario, tmp_path) -> None:
    def run(name: str) -> tuple[object, ...]:
        world = WorldEngine(scenario, seed=7, db_path=tmp_path / name)
        try:
            sim = _sim(world)
            now = world.clock.now
            _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
            _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
            _answer(sim)
            _propose(sim, "out")
            _scheduled(sim, "out")
            outbound = sim.deals["C-OUT"]
            back = sim.deals["C-BACK"]
            return (
                outbound.deal_id,
                back.deal_id,
                outbound.truck_id,
                outbound.pair_cargo_id,
                back.pair_deal_id,
                outbound.carrier_rate_rub,
                back.carrier_rate_rub,
            )
        finally:
            world.close()

    assert run("a.sqlite") == run("b.sqlite")


def test_offer_that_fails_solo_is_judged_as_a_round_and_books_on_propose(engine: WorldEngine) -> None:
    """Форма local-5602: свой груз уже есть, оферта ниже одного рейса, но сходится как обратное плечо.

    В том же тике нет отказа и нет «ещё в силе?». Сделок тоже нет, пока экспедитор не предложит сделку.
    Тогда сначала бронируется свой груз.
    """
    sim = _sim(engine)
    now = engine.clock.now
    own_rate = 7_001.0
    offer_rate = 14_000.0
    own = _flat(now, cargo_id="C-0554", owner_company_id="ТК1", visibility=("ТК1",), price_rub=own_rate)
    offered = _back(now, cargo_id="C-0613", price_rub=offer_rate)
    sim.add_cargo(own)
    assert sim._decide("ТК1", offered, offer_rate) == ("low_rate", None)
    loaded = sim._cost(offered, "ТК1")
    assert loaded == 10_000
    assert combined_margin_clears(own_rate, offer_rate, loaded, loaded)

    _offer_to(sim, offered, "out", "ТК1", offer_rate)
    assert sim._own_and_shared() is False
    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")

    assert _envelopes(sim, "round_ask") == []
    assert _envelopes(sim, "decline") == []
    assert sim.deals == {}
    assert sim.offers["out"].state == "ready" and sim.offers["out"].round_cargo_id == "C-0554"
    _propose(sim, "out")
    assert set(sim.deals) == {"C-0554", "C-0613"}
    assert sim.offers["out"].state == "agreed"
    outbound = sim.deals["C-0554"]
    back = sim.deals["C-0613"]
    assert outbound.kind == "own_fleet" and back.kind == "carriage"
    assert outbound.carrier_rate_rub == own_rate and back.carrier_rate_rub == offer_rate
    assert outbound.truck_id == back.truck_id
    assert outbound.pair_cargo_id == "C-0613" and back.pair_cargo_id == "C-0554"
    assert sim.plans["C-0554"].unload_end <= sim.plans["C-0613"].depart_at
    own_cost = sim._trip_cost(sim.cargos["C-0554"], "ТК1", sim.plans["C-0554"].deadhead_km)
    offer_cost = sim._trip_cost(sim.cargos["C-0613"], "ТК1", sim.plans["C-0613"].deadhead_km)
    assert own_cost is not None and offer_cost is not None
    assert outbound.carrier_rate_rub < own_cost
    assert back.carrier_rate_rub + 1e-6 >= offer_cost
    _scheduled(sim, "out")
    kinds = [message.envelope["type"] for message in _thread(sim, sim.offers["out"].conversation_id)]
    assert "decline" not in kinds and "round_ask" not in kinds
    assert sim.offers["out"].state == "confirmed"


def test_same_tick_close_still_runs_when_another_check_stands_first(engine: WorldEngine) -> None:
    """Проверка перед «Готов от» не отдаёт ход опросу «ещё в силе?» по чужому плечу."""
    document = default_document()
    document["nodes"].append({"id": "fleet", "type": "has_trucks", "x": 40, "y": 100})
    _relink(document, "start", "next", "fleet")
    _relink(document, "fleet", "yes", "quote")
    _relink(document, "fleet", "no", "quote_no")
    _use(engine, "ТК1", document)
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _flat(now, cargo_id="C-OLD", price_rub=20_000), "old", "ТК1", 20_000)
    sim.add_cargo(
        _flat(
            now,
            cargo_id="C-1566",
            owner_company_id=None,
            visibility=("ТК1", "ТК2", "ТК3"),
            shared=True,
            channel="shared",
            price_rub=7_001,
        )
    )
    offered = _back(now, cargo_id="C-1599", price_rub=14_000)
    assert combined_margin_clears(7_001, 14_000, 10_000, 10_000)
    _offer_to(sim, offered, "out", "ТК1", 14_000)

    assert _envelopes(sim, "round_ask") == []
    assert sim.offers["out"].state == "confirmed"
    assert set(sim.deals) >= {"C-1566", "C-1599"}


def test_same_tick_shared_round_closes_without_decline_or_ask(engine: WorldEngine) -> None:
    """Форма local-15549: общий лот уже есть, оферта ниже названного минимума, но круг этого прохода её держит.

    Общий лот в названную ставку не входит. В том же тике нет отказа, нет «ещё в силе?»
    и нет повтора той же ставки: пара закрывается сразу.
    """
    sim = _sim(engine)
    now = engine.clock.now
    shared_rate = 7_001.0
    offer_rate = 14_000.0
    shared = _flat(
        now,
        cargo_id="C-1566",
        owner_company_id=None,
        visibility=("ТК1", "ТК2", "ТК3"),
        shared=True,
        channel="shared",
        price_rub=shared_rate,
    )
    offered = _back(now, cargo_id="C-1599", price_rub=offer_rate)
    sim.add_cargo(shared)
    assert sim._decide("ТК1", offered, offer_rate) == ("low_rate", None)
    loaded = sim._cost(offered, "ТК1")
    assert loaded == 10_000
    assert combined_margin_clears(shared_rate, offer_rate, loaded, loaded)
    named = sim.carrier._named_rate_detail("ТК1", offered)
    assert named is not None and offer_rate + 1e-6 < float(named["rate_rub"])

    _offer_to(sim, offered, "out", "ТК1", offer_rate)
    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")
    sim._own_and_shared()

    assert _envelopes(sim, "decline") == []
    assert _envelopes(sim, "round_ask") == []
    assert _envelopes(sim, "round_answer") == []
    assert set(sim.deals) == {"C-1566", "C-1599"}
    assert sim.offers["out"].state == "confirmed"
    lot = sim.deals["C-1566"]
    back = sim.deals["C-1599"]
    assert lot.kind == "own_fleet" and back.kind == "carriage"
    assert lot.carrier_rate_rub == shared_rate and back.carrier_rate_rub == offer_rate
    assert lot.truck_id == back.truck_id
    assert lot.pair_cargo_id == "C-1599" and back.pair_cargo_id == "C-1566"
    _assert_pair_close(sim, "out", offer_rate)


def test_same_tick_round_follows_a_scheme_that_never_asks(engine: WorldEngine) -> None:
    """Схема «свой груз → везти своей машиной» не закрывает круг даже со ставкой этого тика."""
    document = default_document()
    _relink(document, "own", "next", "own_trip")
    _use(engine, "ТК1", document)
    sim = _sim(engine)
    now = engine.clock.now
    sim.add_cargo(
        _flat(
            now,
            cargo_id="C-1566",
            owner_company_id=None,
            visibility=("ТК1", "ТК2", "ТК3"),
            shared=True,
            channel="shared",
            price_rub=7_001,
        )
    )
    offered = _back(now, cargo_id="C-1599", price_rub=14_000)
    assert combined_margin_clears(7_001, 14_000, 10_000, 10_000)
    _offer_to(sim, offered, "out", "ТК1", 14_000)
    sim._own_and_shared()

    assert sim.offers["out"].state == "declined" and sim.offers["out"].reason == "low_rate"
    assert "C-1599" not in sim.deals
    assert sim.deals.get("C-1566") is None or sim.deals["C-1566"].pair_cargo_id is None
    assert _envelopes(sim, "round_ask") == []
    assert _envelopes(sim, "round_answer") == []


def test_shared_round_below_the_offer_still_declines_without_an_ask(engine: WorldEngine) -> None:
    """Общий лот, с которым круг не проходит, не отменяет отказ и не становится названным минимумом."""
    sim = _sim(engine)
    now = engine.clock.now
    shared = _flat(
        now,
        cargo_id="C-1566",
        owner_company_id=None,
        visibility=("ТК1", "ТК2", "ТК3"),
        shared=True,
        channel="shared",
        price_rub=7_001,
    )
    offered = _back(now, cargo_id="C-1599", price_rub=13_999)
    assert not combined_margin_clears(7_001, 13_999, 10_000, 10_000)
    named = sim.carrier._named_rate_detail("ТК1", offered)
    assert named is not None and named["via_round"] is False
    sim.add_cargo(shared)
    still = sim.carrier._named_rate_detail("ТК1", offered)
    assert still is not None and still["rate_rub"] == named["rate_rub"] and still["via_round"] is False

    _offer_to(sim, offered, "out", "ТК1", 13_999)
    sim._own_and_shared()

    assert sim.deals == {}
    assert sim.offers["out"].state == "declined" and sim.offers["out"].reason == "low_rate"
    assert sim.offers["out"].counter_rate_rub == named["rate_rub"]
    decline = _envelopes(sim, "decline")
    assert len(decline) == 1 and decline[0]["via_round"] is False
    assert _envelopes(sim, "round_ask") == []


def test_offer_short_of_the_own_round_is_still_refused_without_a_same_tick_ask(engine: WorldEngine) -> None:
    """Ставка ниже круга — отказ. Тот же тик не спрашивает «ещё в силе?» и сделок не открывает."""
    sim = _sim(engine)
    now = engine.clock.now
    sim.add_cargo(_flat(now, cargo_id="C-0554", owner_company_id="ТК1", visibility=("ТК1",), price_rub=7_001))
    offered = _back(now, cargo_id="C-0613", price_rub=13_999)
    assert not combined_margin_clears(7_001, 13_999, 10_000, 10_000)
    _offer_to(sim, offered, "out", "ТК1", 13_999)
    sim._own_and_shared()
    sim._forwarder_inbox("Эксп1")
    sim._read_inbox("ТК1")

    assert sim.deals == {}
    assert sim.offers["out"].state == "declined" and sim.offers["out"].reason == "low_rate"
    assert sim.offers["out"].counter_rate_rub == 14_000
    decline = _envelopes(sim, "decline")
    assert len(decline) == 1 and decline[0]["via_round"] is True and decline[0]["min_rate_rub"] == 14_000
    assert _envelopes(sim, "round_ask") == []


def test_eight_legs_ask_the_remembered_cargo_once(engine: WorldEngine) -> None:
    """Пять своих и три общих плеча на один запомненный груз — один вопрос и один ответ.

    В одном проходе ``_own_and_shared`` спрашивает первое подходящее своё плечо.
    Остальные ждут этот ответ и не шлют тот же ``round_ask``. После ответа пара
    закрывается этим плечом, ставка не выдумывается.
    """
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now, cargo_id="C-0721"), "O-C-0721", "ТК1", CLEARS)
    own_ids = ("C-0625", "C-0646", "C-0674", "C-0687", "C-0718")
    shared_ids = ("C-0711", "C-0722", "C-0739")
    for cargo_id in own_ids:
        sim.add_cargo(
            _flat(
                now,
                cargo_id=cargo_id,
                owner_company_id="ТК1",
                visibility=("ТК1",),
                price_rub=CLEARS,
            )
        )
    for cargo_id in shared_ids:
        sim.add_cargo(
            _flat(
                now,
                cargo_id=cargo_id,
                owner_company_id=None,
                visibility=("ТК1", "ТК2", "ТК3"),
                shared=True,
                channel="shared",
                price_rub=CLEARS,
            )
        )

    assert sim._own_and_shared()

    asks = _envelopes(sim, "round_ask")
    assert len(asks) == 1
    assert asks[0]["cargo_id"] == "C-0721"
    assert asks[0]["with_cargo_id"] == "C-0625"
    assert asks[0]["offer_id"] == "O-C-0721"
    assert sim.deals == {}

    _answer(sim)

    answers = _envelopes(sim, "round_answer")
    assert len(answers) == 1
    assert answers[0]["valid"] is True and answers[0]["rate_rub"] == CLEARS
    assert answers[0]["cargo_id"] == "C-0721"
    assert set(sim.deals) == {"C-0625", "C-0721"}
    assert sim.deals["C-0625"].truck_id == sim.deals["C-0721"].truck_id
    assert sim.deals["C-0625"].pair_cargo_id == "C-0721"
    assert sim.deals["C-0721"].carrier_rate_rub == CLEARS

    sim._own_and_shared()
    assert len(_envelopes(sim, "round_ask")) == 1
    assert len(_envelopes(sim, "round_answer")) == 1
    assert set(sim.deals) == {"C-0625", "C-0721"}
