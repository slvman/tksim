"""Бронь машины только после повторного подтверждения сделки.

Опрос → «Готов» (без брони) → экспедитор ранжирует и предлагает сделку лучшему →
ТК подтверждает перевозку → экспедитор бронирует машину и заключает сделку.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from test_phase1_sim import _cargo, _offer
from tksim.bus.envelope import PREFIX
from tksim.rates.provider import FixtureRateProvider, GapRateProvider
from tksim.scenario import Scenario
from tksim.sim.planner import plan_trip
from tksim.sim.runner import LIVE_STATES, Negotiation, WorldSim, _money
from tksim.world.engine import WorldEngine
from tksim.world.movement import add_work, subtract_work

NEIGHBOUR = {"msk": "yar", "yar": "msk", "vlg": "rnd", "rnd": "vlg", "kzn": "sam", "sam": "kzn"}
FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"


def _sim(engine: WorldEngine, carriers: tuple[str, ...]) -> WorldSim:
    sim = WorldSim(engine, GapRateProvider(), seed=3)
    sim._targets = lambda forwarder_id, cargo: list(carriers)
    return sim


def _texts(sim: WorldSim, conversation_id: str) -> list[str]:
    return [
        "\n".join(line for line in message.text.splitlines() if not line.startswith(PREFIX))
        for message in sim.bus.messages.values()
        if message.conversation_id == conversation_id
    ]


def _types(sim: WorldSim, conversation_id: str) -> list[str]:
    return [
        message.envelope["type"]
        for message in sim.bus.messages.values()
        if message.conversation_id == conversation_id and message.envelope
    ]


def _no_bindings(engine: WorldEngine) -> bool:
    return all(not truck.bindings for truck in engine.trucks.values())


def _fill(sim: WorldSim, truck_id: str, *, deals: bool = False) -> None:
    """Две будущие привязки — у машины не остаётся слота под новый груз."""
    engine = sim.engine
    truck = engine.trucks[truck_id]
    for index in range(2):
        here = truck.bindings[-1].dest if truck.bindings else truck.city
        cargo = _cargo(
            engine.clock.now,
            cargo_id=f"F-{truck_id}-{index}",
            owner_company_id=truck.company_id,
            visibility=(),
            origin=here,
            dest=NEIGHBOUR[here],
        )
        plan = plan_trip(engine, truck, cargo)
        assert plan is not None
        if deals:
            sim.add_cargo(cargo)
            assert sim._commit(plan, kind="own_fleet", customer=truck.company_id, rate=None, offer_id=None)
        else:
            assert engine.assign(
                truck_id,
                cargo.cargo_id,
                origin=plan.origin_city,
                dest=plan.dest_city,
                window_from=plan.depart_at,
                window_to=plan.unload_end,
            ).ok


def _ready_offer(sim: WorldSim, cargo, offer_id: str, carrier_id: str, forwarder_id: str, rate: int):
    """Опрос по живой шине; ставка выше порога мгновенного взятия — ТК сразу отвечает «Готов»."""
    conversation = sim.bus.start(forwarder_id=forwarder_id, carrier_id=carrier_id, cargo_id=cargo.cargo_id, title="ETK")
    envelope = _offer(cargo, offer_id, carrier_id, rate)
    envelope["forwarder_id"] = forwarder_id
    sim._on_offer(carrier_id, envelope, conversation.conversation_id)
    offer = sim.offers[offer_id]
    assert offer.state == "ready"
    return offer


def _negotiation(sim: WorldSim, cargo, forwarder_id: str, offered: dict[str, str]) -> Negotiation:
    negotiation = Negotiation(
        forwarder_id=forwarder_id,
        margin_pct=15,
        round=1,
        collect_until=sim.engine.clock.now - timedelta(minutes=1),
        offered=offered,
        price_asked=True,
    )
    sim.negotiations[cargo.cargo_id] = negotiation
    return negotiation


def _ready_after_ask(sim: WorldSim) -> dict[str, object]:
    """Запрос цены → ставка ТК → опрос по ней → закрытие окна вариантов → «Готов»."""
    sim._settle()
    for carrier_id in list(sim.boards):
        sim._close_board(carrier_id)
    return {
        offer.carrier_id: offer
        for offer in sim.offers.values()
        if offer.state == "ready" and not offer.ask_price
    }


def test_ready_reply_does_not_book_the_truck(engine: WorldEngine) -> None:
    sim = _sim(engine, ("ТК1",))
    now = engine.clock.now
    cargo = _cargo(now, cargo_id="C-READY", price_rub=14_000.0)
    sim.add_cargo(cargo)
    by_carrier = _ready_after_ask(sim)
    offer = by_carrier["ТК1"]
    assert offer.state == "ready" and offer.truck_id and offer.ready_at == now
    assert offer.rate_rub == 11_200
    assert "Готов, машина" in _texts(sim, offer.conversation_id)[-1]
    ready = next(m.envelope for m in sim.bus.messages.values() if m.envelope["type"] == "ready")
    assert ready["truck_id"] == offer.truck_id and ready["rate_rub"] == 11_200 and ready["eta_pickup"]
    assert _no_bindings(engine)
    assert engine.cargo_at(offer.truck_id, now) is None
    assert not hasattr(sim, "reservations")

    other = _cargo(now, cargo_id="C-OTHER", owner_company_id="ТК1", visibility=("ТК1",), dest="yar")
    sim.add_cargo(other)
    truck = engine.trucks[offer.truck_id]
    plan = plan_trip(engine, truck, other)
    assert plan is not None
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=None, offer_id=None)
    assert engine.cargo_at(offer.truck_id, plan.depart_at) == "C-OTHER"

    sim._settle()
    deal = sim.deals[cargo.cargo_id]
    assert deal.kind == "carriage" and deal.carrier_id == "ТК1"
    assert offer.state == "confirmed"
    engine.audit()


def test_forwarder_ranks_ready_carriers_and_books_only_after_carriage_confirm(engine: WorldEngine) -> None:
    """Две уже готовые ТК: раньше подача выигрывает; вторая снимается после брони (без параллельных ставок)."""
    sim = _sim(engine, ("ТК2", "ТК1"))
    cargo = _cargo(engine.clock.now, cargo_id="C-RANK", price_rub=29_000.0)
    sim.add_cargo(cargo)
    far = _ready_offer(sim, cargo, "far", "ТК2", "Эксп1", 24_650)
    near = _ready_offer(sim, cargo, "near", "ТК1", "Эксп1", 24_650)
    assert near.eta < far.eta
    near_rate = int(near.rate_rub)
    negotiation = _negotiation(sim, cargo, "Эксп1", {"ТК2": "far", "ТК1": "near"})

    assert sim._advance_negotiation("Эксп1", cargo, negotiation)
    assert near.state == "proposed" and far.state == "ready"
    assert _texts(sim, near.conversation_id)[-1] == f"Предлагаю заключить сделку по ставке {_money(near_rate)} ₽."
    assert _types(sim, far.conversation_id) == ["ready"]
    assert _no_bindings(engine)

    sim._carriers()
    assert near.state == "agreed"
    assert _texts(sim, near.conversation_id)[-1] == "Подтверждаю перевозку."
    assert _no_bindings(engine) and cargo.cargo_id not in sim.deals

    sim._forwarders()
    deal = sim.deals[cargo.cargo_id]
    assert near.state == "confirmed" and deal.carrier_id == "ТК1" and deal.truck_id == near.truck_id
    assert engine.cargo_at(near.truck_id, sim.plans[cargo.cargo_id].depart_at) == cargo.cargo_id
    assert far.state == "released"
    assert _texts(sim, near.conversation_id)[1:] == [
        f"Предлагаю заключить сделку по ставке {_money(near_rate)} ₽.",
        "Подтверждаю перевозку.",
        f"Рейс назначен, сделка {deal.deal_id}.",
    ]
    assert _texts(sim, far.conversation_id)[-1] == "Снимаю."
    sim._carriers()
    assert not sim.bus.conversations[far.conversation_id].open
    assert not sim.bus.conversations[near.conversation_id].open
    engine.audit()


def test_scheduled_closes_the_deal_dialog_and_frees_the_slot(engine: WorldEngine) -> None:
    sim = _sim(engine, ("ТК1",))
    sim.bus.dialog_limit = 1
    cargo = _cargo(engine.clock.now, cargo_id="C-SLOT", price_rub=14_000.0)
    sim.add_cargo(cargo)
    by_carrier = _ready_after_ask(sim)
    offer = by_carrier["ТК1"]
    sim._forwarders()
    sim._carriers()
    conversation = sim.bus.conversations[offer.conversation_id]
    assert offer.state == "agreed" and conversation.open
    assert sim.bus.open_count("Эксп1") == sim.bus.open_count("ТК1") == 1
    assert sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-NEXT", title="ETK") is None

    sim._forwarders()
    deal = sim.deals[cargo.cargo_id]
    assert offer.state == "confirmed"
    assert _texts(sim, offer.conversation_id)[-1] == f"Рейс назначен, сделка {deal.deal_id}."
    assert not conversation.open
    assert sim.bus.open_count("Эксп1") == sim.bus.open_count("ТК1") == 0
    assert sim.bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-NEXT", title="ETK") is not None
    sim._carriers()
    scheduled = [
        message
        for message in sim.bus.messages.values()
        if message.conversation_id == offer.conversation_id and message.envelope["type"] == "scheduled"
    ]
    assert len(scheduled) == 1 and scheduled[0].acked
    engine.audit()


def test_carrier_backs_out_and_the_next_ready_carrier_gets_the_deal_at_once(engine: WorldEngine) -> None:
    sim = _sim(engine, ("ТК1", "ТК2"))
    start = engine.clock.now
    cargo = _cargo(start, cargo_id="C-BACKOUT", price_rub=29_000.0)
    sim.add_cargo(cargo)
    first = _ready_offer(sim, cargo, "first", "ТК1", "Эксп1", 24_650)
    second = _ready_offer(sim, cargo, "second", "ТК2", "Эксп1", 24_650)
    negotiation = _negotiation(sim, cargo, "Эксп1", {"ТК1": "first", "ТК2": "second"})
    assert sim._advance_negotiation("Эксп1", cargo, negotiation)
    assert first.state == "proposed" and second.state == "ready"

    for truck in sim._company_trucks("ТК1"):
        _fill(sim, truck.truck_id, deals=True)
    sim._carriers()
    assert first.state == "declined" and first.reason == "truck_busy"
    assert _texts(sim, first.conversation_id)[-1] == "Отказ: машина занята."

    sim._forwarders()
    assert engine.clock.now == start
    assert second.state == "proposed"
    sim._carriers()
    sim._forwarders()
    deal = sim.deals[cargo.cargo_id]
    assert deal.carrier_id == "ТК2" and second.state == "confirmed"
    assert sim.negotiations[cargo.cargo_id].round == 1
    engine.audit()


def _contested(engine: WorldEngine):
    """ТК1 с одной свободной машиной готов на два груза: выгодный A (Эксп1) и дешевле B (Эксп2)."""
    sim = _sim(engine, ("ТК1",))
    now = engine.clock.now
    for truck in sim._company_trucks("ТК1")[1:]:
        _fill(sim, truck.truck_id)
    rich = _cargo(now, cargo_id="C-A", dest="krd", dest_city_id=120)
    cheap = _cargo(
        now,
        cargo_id="C-B",
        owner_company_id="Эксп2",
        visibility=("Эксп2",),
    )
    sim.add_cargo(rich)
    sim.add_cargo(cheap)
    a = _ready_offer(sim, rich, "a", "ТК1", "Эксп1", 20_000)
    b = _ready_offer(sim, cheap, "b", "ТК1", "Эксп2", 11_700)
    assert a.truck_id == b.truck_id == "ТК1-1"
    neg_a = _negotiation(sim, rich, "Эксп1", {"ТК1": "a"})
    neg_b = _negotiation(sim, cheap, "Эксп2", {"ТК1": "b"})
    assert sim._advance_negotiation("Эксп2", cheap, neg_b)
    assert b.state == "proposed"
    sim._carriers()
    assert b.state == "proposed" and b.stall_until is not None and "b" in sim.stalled
    assert _types(sim, b.conversation_id) == ["ready", "propose_deal"]
    return sim, rich, cheap, a, b, neg_a


def test_carrier_stalls_for_a_richer_deal_on_the_same_truck_and_then_says_truck_busy(engine: WorldEngine) -> None:
    sim, rich, cheap, a, b, neg_a = _contested(engine)
    assert sim._advance_negotiation("Эксп1", rich, neg_a)
    sim._carriers()
    assert a.state == "agreed" and b.state == "proposed"
    sim._forwarders()
    assert sim.deals[rich.cargo_id].truck_id == "ТК1-1"
    sim._carriers()
    assert b.state == "declined" and b.reason == "truck_busy"
    assert _texts(sim, b.conversation_id)[-1] == "Отказ: машина занята."
    assert cheap.cargo_id not in sim.deals
    assert not sim.stalled
    engine.audit()


def test_stalled_carrier_confirms_here_when_the_richer_deal_falls_through(engine: WorldEngine) -> None:
    sim, rich, cheap, a, b, _neg_a = _contested(engine)
    sim._send_release(a)
    sim._carriers()
    assert b.state == "agreed"
    sim._forwarders()
    assert sim.deals[cheap.cargo_id].truck_id == "ТК1-1"
    engine.audit()


def test_stall_is_bounded_and_the_carrier_decides_here(engine: WorldEngine) -> None:
    sim, rich, cheap, a, b, _neg_a = _contested(engine)
    seconds = (b.stall_until - engine.clock.now).total_seconds()
    assert seconds == max(40 * 60, 20 * engine.clock.accel)
    engine.advance_to(b.stall_until)
    sim._fire_agenda()
    assert b.state == "agreed" and a.state == "ready"
    sim._settle()
    assert sim.deals[cheap.cargo_id].carrier_id == "ТК1"


def test_stall_duration_follows_carrier_stall_max_min(engine: WorldEngine) -> None:
    """Пауза ради выгодного — явный параметр компании; дефолт 40, правка меняет срок."""
    from dataclasses import replace

    sim, _rich, _cheap, _a, b, _neg = _contested(engine)
    assert (b.stall_until - engine.clock.now).total_seconds() == 40 * 60
    sim.engine.scenario = replace(
        sim.engine.scenario,
        companies=tuple(
            replace(item, policy=replace(item.policy, carrier_stall_max_min=15))
            if item.company_id == "ТК1"
            else item
            for item in sim.engine.scenario.companies
        ),
    )
    sim._stop_stall(b)
    assert sim._answer_proposal(b, patient=True)
    assert (b.stall_until - engine.clock.now).total_seconds() == 15 * 60


def test_carrier_compares_both_rounds_before_waiting_for_a_rival(engine: WorldEngine) -> None:
    """Оба кандидата дополняют взятое плечо: более выгодный круг не ждёт более слабый."""
    sim = _sim(engine, ("ТК1",))
    now = engine.clock.now
    for truck in sim._company_trucks("ТК1")[1:]:
        _fill(sim, truck.truck_id)
    truck = sim._company_trucks("ТК1")[0]
    # Домашняя машина: Москва → Казань, затем оба кандидата грузятся в Казани после выгрузки.
    # Окна погрузки нет (ETK-129): успевание — до срока снятия груза.
    first = _cargo(
        now,
        cargo_id="C-LEG1",
        owner_company_id="ТК1",
        visibility=("ТК1",),
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        price_rub=100_000.0,
    )
    sim.add_cargo(first)
    plan = plan_trip(engine, truck, first)
    assert plan is not None
    assert sim._commit(plan, kind="own_fleet", customer="ТК1", rate=100_000, offer_id=None)
    # kzn→msk: соло слабее второго кандидата, но пара с C-LEG1 сильнее его соло.
    round_back = _cargo(
        now,
        cargo_id="C-ROUND",
        origin="kzn",
        dest="msk",
        origin_city_id=80,
        dest_city_id=3611,
    )
    # kzn→yar тоже дополняет C-LEG1, поэтому сравнивать надо прибыль обеих пар.
    solo_better = _cargo(
        now,
        cargo_id="C-SOLO",
        owner_company_id="Эксп2",
        visibility=("Эксп2",),
        origin="kzn",
        dest="yar",
        origin_city_id=80,
        dest_city_id=290,
    )
    sim.add_cargo(round_back)
    sim.add_cargo(solo_better)
    rival = _ready_offer(sim, round_back, "round", "ТК1", "Эксп1", 68_000)
    cheap = _ready_offer(sim, solo_better, "solo", "ТК1", "Эксп2", 71_100)
    assert rival.truck_id == cheap.truck_id == truck.truck_id
    rival_plan = plan_trip(engine, truck, round_back)
    cheap_plan = plan_trip(engine, truck, solo_better)
    assert rival_plan is not None and cheap_plan is not None
    rival_cost = sim._trip_cost(round_back, "ТК1", rival_plan.deadhead_km)
    cheap_cost = sim._trip_cost(solo_better, "ТК1", cheap_plan.deadhead_km)
    first_cost = sim._trip_cost(first, "ТК1", plan.deadhead_km)
    assert rival_cost is not None and cheap_cost is not None and first_cost is not None
    rival_solo = 68_000 - rival_cost
    cheap_solo = 71_100 - cheap_cost
    pair = 100_000 + 68_000 - first_cost - rival_cost
    assert rival_solo < cheap_solo < pair
    # Выгода диалога — результат маршрута на машино-день. У обоих кандидатов это круг со взятым
    # плечом: круг с C-SOLO даёт больше и одиночного рейса с ним, и круга с C-ROUND.
    cheap_day = sim.carrier._rival_profit(cheap, truck.truck_id)
    rival_day = sim.carrier._rival_profit(rival, truck.truck_id)
    assert cheap_day is not None and rival_day is not None and cheap_day > rival_day
    solo_days = (cheap_plan.unload_end - plan.unload_end).total_seconds() / 86400
    assert cheap_day > cheap_solo / solo_days
    neg = _negotiation(sim, solo_better, "Эксп2", {"ТК1": "solo"})
    assert sim._advance_negotiation("Эксп2", solo_better, neg)
    assert cheap.state == "proposed"
    sim._carriers()
    assert cheap.state == "agreed" and cheap.stall_until is None and "solo" not in sim.stalled


def _timeout_setup(engine: WorldEngine, *, both_stall: bool):
    """Груз Эксп1 из Волгограда: ТК2 ближе и получает предложение первым, но молчит ради выгодного Y."""
    sim = _sim(engine, ("ТК2", "ТК1"))
    now = engine.clock.now
    for carrier_id in ("ТК2", "ТК1") if both_stall else ("ТК2",):
        for truck in sim._company_trucks(carrier_id)[1:]:
            _fill(sim, truck.truck_id)
    cargo = _cargo(now, cargo_id="C-X", origin="vlg", dest="msk", origin_city_id=36, dest_city_id=3611)
    # Y выгоднее X на одной машине, но в круг с X не встаёт: срок снятия Y через 2 рабочих часа.
    # Иначе ТК спросила бы запомненный Y и не ответила «Готов» на X.
    scenario = engine.scenario
    deadline = add_work(now, 2 * 3600, day_start=scenario.day_start, day_end=scenario.day_end)
    almost_gone = subtract_work(
        deadline,
        scenario.cargo.expire_days * scenario.day_seconds,
        day_start=scenario.day_start,
        day_end=scenario.day_end,
    )
    rival_y = _cargo(
        now,
        cargo_id="C-Y",
        owner_company_id="Эксп2",
        visibility=(),
        origin="vlg",
        dest="yar",
        origin_city_id=36,
        dest_city_id=290,
        created_at=almost_gone,
    )
    sim.add_cargo(cargo)
    sim.add_cargo(rival_y)
    # Не снимать Y по expire, пока идёт сценарий: короткий deadline только для плана круга.
    sim._expire_at[rival_y.cargo_id] = now + timedelta(days=30)
    y = _ready_offer(sim, rival_y, "y", "ТК2", "Эксп2", 22_000)
    x2 = _ready_offer(sim, cargo, "x2", "ТК2", "Эксп1", 17_000)
    z = None
    if both_stall:
        # Z тоже не пара к X: короткий срок снятия и длинное плечо.
        rival_z = _cargo(
            now,
            cargo_id="C-Z",
            owner_company_id="Эксп3",
            visibility=(),
            dest="krd",
            dest_city_id=120,
            created_at=almost_gone,
        )
        sim.add_cargo(rival_z)
        sim._expire_at[rival_z.cargo_id] = now + timedelta(days=30)
        # 24 000 ₽ держит прибыль Z выше, чем у X за 28 000 с подгоном Москва → Волгоград.
        z = _ready_offer(sim, rival_z, "z", "ТК1", "Эксп3", 24_000)
        # Z помнится для круга; без старого короткого окна пара Z→X могла бы сложиться —
        # убираем из памяти, чтобы x1 шёл обычным «Готов», как задумано в сценарии.
        sim.carrier.memory.get("ТК1", {}).pop(rival_z.cargo_id, None)
    # ТК1 стоит в Москве и едет в Волгоград порожняком: 17 000 это плечо уже не берёт.
    # 28 000 — мгновенное «Готов», но прибыль меньше, чем у Z: ТК1 молчит ради Z.
    x1 = _ready_offer(sim, cargo, "x1", "ТК1", "Эксп1", 28_000)
    assert x2.truck_id == y.truck_id
    negotiation = _negotiation(sim, cargo, "Эксп1", {"ТК2": "x2", "ТК1": "x1"})
    assert sim._advance_negotiation("Эксп1", cargo, negotiation)
    assert x2.state == "proposed" and x1.state == "ready"
    sim._carriers()
    assert x2.state == "proposed" and "x2" in sim.stalled

    assert not sim._advance_negotiation("Эксп1", cargo, negotiation)
    assert negotiation.deal_wait_until == engine.clock.now + timedelta(seconds=max(20 * 60, 10 * engine.clock.accel))
    assert negotiation.deal_wait_until < x2.stall_until
    engine.advance_to(negotiation.deal_wait_until)
    sim._forwarders()
    assert x1.state == "proposed" and x2.state == "proposed"
    assert negotiation.proposed == ["x2", "x1"]
    assert _types(sim, x2.conversation_id)[-1] == "propose_deal"
    return sim, cargo, negotiation, x1, x2, y, z


def test_forwarder_timeout_offers_the_next_carrier_and_the_later_confirmer_gets_released(engine: WorldEngine) -> None:
    sim, cargo, negotiation, x1, x2, y, _z = _timeout_setup(engine, both_stall=False)
    truck_x2 = x2.truck_id
    sim._send_release(y)
    sim._carriers()
    assert x1.state == "agreed" and x2.state == "agreed"
    assert _no_bindings_for(engine, cargo.cargo_id)
    confirms = [m.envelope["offer_id"] for m in sim.bus.messages.values() if m.envelope["type"] == "deal_confirm"]
    assert confirms == ["x1", "x2"]

    sim._forwarders()
    deal = sim.deals[cargo.cargo_id]
    assert deal.carrier_id == "ТК1" and x1.state == "confirmed" and negotiation.chosen == "x1"
    assert x2.state == "released"
    assert _texts(sim, x2.conversation_id)[-2:] == ["Подтверждаю перевозку.", "Снимаю."]
    assert not engine.trucks[truck_x2].bindings
    sim._carriers()
    assert not sim.bus.conversations[x2.conversation_id].open
    assert sim._on_deal_confirm("Эксп1", {"offer_id": "x2"}) is False
    assert not engine.trucks[truck_x2].bindings
    engine.audit()


def test_forwarder_timeout_but_the_first_carrier_confirms_first_and_wins(engine: WorldEngine) -> None:
    sim, cargo, negotiation, x1, x2, y, z = _timeout_setup(engine, both_stall=True)
    sim._carriers()
    assert x1.state == "proposed" and "x1" in sim.stalled
    sim._send_release(y)
    sim._carriers()
    assert x2.state == "agreed" and x1.state == "proposed"
    sim._forwarders()
    deal = sim.deals[cargo.cargo_id]
    assert deal.carrier_id == "ТК2" and x2.state == "confirmed"
    assert x1.state == "released" and "x1" not in sim.stalled
    assert _texts(sim, x1.conversation_id)[-1] == "Снимаю."
    assert z.state == "ready"
    engine.audit()


def _no_bindings_for(engine: WorldEngine, cargo_id: str) -> bool:
    return all(binding.cargo_id != cargo_id for truck in engine.trucks.values() for binding in truck.bindings)


def test_week_books_only_after_carriage_confirm_and_keeps_invariants(scenario: Scenario, tmp_path) -> None:
    engine = WorldEngine(scenario, seed=4, db_path=tmp_path / "week.sqlite")
    try:
        sim = WorldSim(engine, FixtureRateProvider.from_path(FIXTURE), seed=4)
        summary = sim.run_until(scenario.clock_start + timedelta(days=7))
        engine.audit()
    finally:
        engine.close()
    assert summary.created == summary.delivered + summary.expired + summary.open
    carriage = [deal for deal in sim.deals.values() if deal.kind == "carriage"]
    assert carriage
    for deal in carriage:
        offer = sim.offers[deal.offer_id]
        assert offer.state == "confirmed" and offer.truck_id == deal.truck_id
        rows = [
            message
            for message in sim.bus.messages.values()
            if message.conversation_id == offer.conversation_id and message.envelope.get("offer_id") == offer.offer_id
        ]
        kinds = [message.envelope["type"] for message in rows]
        assert kinds[-1] == "scheduled"
        assert rows[-1].sim_at == deal.created_at
        # «Готов» есть у обычного закрытия. Круг по памяти его не говорит,
        # но предложение сделки и подтверждение стоят перед «Рейс назначен».
        assert kinds[-3:] == ["propose_deal", "deal_confirm", "scheduled"]
        assert rows[-2].sim_at <= deal.created_at
        if not deal.pair_cargo_id:
            # Одним рейсом сделку может предложить и сама ТК — после ответа на её вопрос о ставке.
            assert kinds[-4] in {"ready", "round_answer"}
    states = {offer.state for offer in sim.offers.values()}
    assert states <= {"sent", "declined", "released", "confirmed"} | LIVE_STATES
    for company in scenario.companies:
        assert sim.bus.open_count(company.company_id) <= scenario.policy.open_dialogs_max
    for conversation in sim.bus.conversations.values():
        if not conversation.open:
            continue
        latest = [offer for offer in sim.offers.values() if offer.conversation_id == conversation.conversation_id][-1:]
        assert not latest or latest[0].state in {"sent"} | LIVE_STATES
