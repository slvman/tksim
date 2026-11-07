"""Память ставок экспедитора и закрытие пары «в круг» только после подтверждения."""

from __future__ import annotations

from datetime import timedelta

from test_phase1_sim import _cargo, _offer
from tksim.agents.rules import combined_margin_clears
from tksim.bus.envelope import PREFIX
from tksim.cargo.ladder import Ladder
from tksim.rates.provider import GapRateProvider
from tksim.scenario import Scenario
from tksim.sim.runner import WorldSim
from tksim.sim.types import _money
from tksim.web.company import build_company
from tksim.web.feed import cargo_card
from tksim.web.snapshot import build_snapshot
from tksim.world.engine import WorldEngine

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
    """Хвост диалога: предложение, подтверждение, затем «Рейс назначен»."""
    offer = sim.offers[offer_id]
    messages = _thread(sim, offer.conversation_id)
    assert [message.envelope["type"] for message in messages][-3:] == ["propose_deal", "deal_confirm", "scheduled"]
    propose, confirm, scheduled = messages[-3:]
    deal = sim.deals[offer.cargo_id]
    assert _human(propose.text) == f"Предлагаю заключить сделку по ставке {_money(rate)} ₽."
    assert propose.sender == offer.forwarder_id and propose.recipient == offer.carrier_id
    assert propose.envelope["rate_rub"] == int(rate) and propose.envelope["truck_id"] == deal.truck_id
    assert _human(confirm.text) == "Подтверждаю перевозку."
    assert confirm.sender == offer.carrier_id and confirm.recipient == offer.forwarder_id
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
    _answer(sim)

    assert _envelopes(sim, "round_ask") == []
    assert sim.deals == {}
    assert sim.offers["out"].state == "declined" and sim.offers["out"].reason == "low_rate"
    loaded = sim._trip_cost(sim.cargos["C-OUT"], "ТК1", 0)
    assert loaded == 10_000
    assert not combined_margin_clears(AT_THRESHOLD, AT_THRESHOLD, loaded, loaded)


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
    assert set(sim.deals) == {"C-OUT", "C-BACK"}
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
    calls = {"n": 0}
    original = sim._try_commit_many

    def wrapped(plan, **kwargs):
        for offer_id in ("out", "back"):
            kinds = [message.envelope["type"] for message in _thread(sim, sim.offers[offer_id].conversation_id)]
            assert kinds[-2:] == ["propose_deal", "deal_confirm"]
            assert "scheduled" not in kinds
        if calls["n"] == 0:
            assert sim.deals == {}
        calls["n"] += 1
        return original(plan, **kwargs)

    sim._try_commit_many = wrapped
    _answer(sim)

    assert calls["n"] == 1
    assert set(sim.deals) == {"C-OUT", "C-BACK"}
    assert sim.deals["C-OUT"].carrier_rate_rub == CLEARS
    assert sim.deals["C-BACK"].carrier_rate_rub == answered
    _assert_pair_close(sim, "out", CLEARS)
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


def test_feed_and_company_payloads_include_the_pair_link(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
    _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
    _answer(sim)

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


def test_same_seed_closes_the_same_pair(scenario: Scenario, tmp_path) -> None:
    def run(name: str) -> tuple[object, ...]:
        world = WorldEngine(scenario, seed=7, db_path=tmp_path / name)
        try:
            sim = _sim(world)
            now = world.clock.now
            _offer_to(sim, _back(now), "back", "ТК1", CLEARS)
            _offer_to(sim, _out(now), "out", "ТК1", CLEARS)
            _answer(sim)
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
