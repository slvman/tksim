from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tksim.agents.rules import (
    INSTANT_MARGIN_EXTRA,
    away_tail,
    carrier_margin,
    chain_margin,
    collection_minutes,
    cost_rub,
    deadline_seconds,
    direction_margin,
    idle_relief,
    minimum_rate,
    offer_rate,
    passes_margin,
    reduce_margin,
    starting_margin_pct,
)
from tksim.bus.envelope import parse, render
from tksim.bus.local import LocalBus
from tksim.cargo.generator import CargoGenerator, visibility_count
from tksim.cargo.ladder import (
    DEFAULT_SOLO_CEILING_MARKUP_PCT,
    DEFAULT_SOLO_START_MARKUP_PCT,
    make_ladder,
    markup_factor,
    step_pct,
)
from tksim.cargo.model import Claim, claim_winner
from tksim.money import rubles
from tksim.rates.provider import (
    FixtureRateProvider,
    GapRateProvider,
    average_prices_payload,
)
from tksim.rates.quote import mean_spread, parse_average_prices
from tksim.scenario import Scenario

FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"


def test_ladder_step_picks_one_outcome_then_the_band() -> None:
    assert step_pct(0.0, 2) == 0
    assert step_pct(0.099, 5) == 0
    assert step_pct(0.10, 2) == 2
    assert step_pct(0.10, 5) == 5
    assert step_pct(0.699, 3.5) == 3.5
    assert step_pct(0.70, 3) == 5
    assert step_pct(1, 2) == 5
    with pytest.raises(ValueError):
        step_pct(1.01, 3)
    with pytest.raises(ValueError):
        step_pct(0.2, 1.9)


def test_ladder_starts_above_average_and_stops_at_the_ceiling() -> None:
    ladder = make_ladder(10_000, 5)
    assert ladder.start_rub == 11_500
    assert ladder.ceiling_rub == 11_000
    assert ladder.price_after(0) == 11_500
    assert ladder.price_after(9) == 11_500
    flat = make_ladder(10_000, 0, ceiling_rub=20_000)
    assert flat.start_rub == 11_500
    assert flat.price_after(48) == 11_500
    rising = make_ladder(10_000, 5, ceiling_rub=20_000)
    assert rising.price_after(0) == 11_500
    assert rising.price_after(1) == 12_000
    assert rising.price_after(9) == 16_000
    capped = make_ladder(10_000, 5, ceiling_rub=14_000)
    assert capped.price_after(9) == 14_000
    assert capped.price_after(40) == 14_000
    shared = make_ladder(10_000, 5, shared=True)
    assert shared.start_rub == 10_000
    assert shared.ceiling_rub == 10_000
    assert shared.price_after(9) == 10_000
    kopecks = make_ladder(10_000.5, 2.5, ceiling_rub=20_000)
    assert kopecks.average_rub == 10_001
    assert kopecks.start_rub == 11_501
    assert kopecks.price_after(1) == 11_751
    assert offer_rate(10, 15) == 9


def test_margin_rules_use_percentage_points_and_keep_the_floor() -> None:
    assert offer_rate(10_000, 15) == 8_500
    assert starting_margin_pct(desired=15, lift_max=20, spread=8, mean_spread=8.5, roll=1) == 15
    assert starting_margin_pct(desired=15, lift_max=20, spread=None, mean_spread=8, roll=1) == 15
    assert starting_margin_pct(desired=15, lift_max=20, spread=30, mean_spread=8.5, roll=0) == 15
    assert starting_margin_pct(desired=15, lift_max=20, spread=30, mean_spread=8.5, roll=1) == 35
    assert reduce_margin(35, 10, 10) == 25
    assert reduce_margin(15, 10, 10) == 10
    assert reduce_margin(10, 10, 10) == 10
    assert collection_minutes(0, 0, 20) == 0
    assert collection_minutes(1, 0, 20) == 20
    assert deadline_seconds(30, bus_mode="panda", accel=1, real_floor_seconds=20) == 30 * 60
    assert deadline_seconds(60, bus_mode="panda", accel=600, real_floor_seconds=40) == 40 * 600
    assert deadline_seconds(40, bus_mode="local", accel=3600, real_floor_seconds=20) == 40 * 60
    assert cost_rub(8_200, 1) == 8_200


def test_carrier_margin_is_direction_idle_and_chain() -> None:
    assert direction_margin("kzn", "msk", "msk") == 4
    assert direction_margin("msk", "kzn", "msk") == 12
    assert direction_margin("msk", "msk", "msk") == 12
    assert direction_margin("kzn", "sam", "msk") == 10
    assert idle_relief(0) == 0
    assert idle_relief(3) == 1
    assert idle_relief(1.5) == 0.5
    assert idle_relief(24) == 8
    assert idle_relief(30) == 8
    assert chain_margin(0) == 0
    assert chain_margin(1) == 3
    assert chain_margin(3) == 9
    assert chain_margin(4) == 9
    assert away_tail(["kzn", "sam"], "msk") == 2
    assert away_tail(["kzn", "msk", "sam", "nnov"], "msk") == 2
    assert away_tail(["sam", "msk"], "msk") == 0
    assert carrier_margin(direction=4, idle_hours=0, away_trips=0) == 4
    assert carrier_margin(direction=12, idle_hours=0, away_trips=0) == 12
    assert carrier_margin(direction=12, idle_hours=6, away_trips=0) == 10
    assert carrier_margin(direction=12, idle_hours=0, away_trips=2) == 18
    assert carrier_margin(direction=4, idle_hours=24, away_trips=0) == 0
    assert carrier_margin(direction=30, idle_hours=0, away_trips=10) == 30
    assert minimum_rate(10_000, 4) < minimum_rate(10_000, 12)
    leave = minimum_rate(10_000, 12)
    assert passes_margin(leave, 10_000, 12)
    assert not passes_margin(leave - 1, 10_000, 12)
    instant = 12 + INSTANT_MARGIN_EXTRA
    ready = minimum_rate(10_000, instant)
    assert passes_margin(ready, 10_000, instant)
    assert not passes_margin(ready - 1, 10_000, instant)


def test_rate_fixture_is_demo_and_does_not_rescale_weight() -> None:
    provider = FixtureRateProvider.from_path(FIXTURE)
    quote = provider.quote(from_city_id=3611, to_city_id=80, body_type="tent", weight_t=20)
    # 1,8 × (40 + (3611 + 80) % 15): фикстура поднята, чтобы потолок лестницы проходил 79 ₽/км.
    per_km = 74
    assert quote.demo is True
    assert quote.source == "average_prices"
    assert quote.vat_basis == "without_vat"
    assert quote.average_rub_per_km == per_km
    assert quote.usable_average() == per_km * quote.distance_km
    # Нижняя 65 и верхняя 119 ₽/км × 820 км — те же поля снимка, что и средняя.
    assert quote.bounds_rub() == (65 * 820, 119 * 820)
    # Потолок роста соло — максимум средних (Average 74 и верх 119) × 1,10, не низ разброса 65.
    assert quote.average_ceiling_rub() == 119 * 820
    assert quote.growth_ceiling_rub(shared=False) == rubles(
        (119 * 820) * markup_factor(DEFAULT_SOLO_CEILING_MARKUP_PCT)
    )
    assert quote.growth_ceiling_rub(shared=True) == quote.usable_average() == 74 * 820
    lighter = provider.quote(from_city_id=3611, to_city_id=80, body_type="tent", weight_t=12)
    assert lighter.source == "gap"
    assert lighter.usable_average() is None
    assert lighter.bounds_rub() == (None, None)
    gap = GapRateProvider().quote(from_city_id=3611, to_city_id=80, body_type="tent", weight_t=20)
    assert gap.source == "gap"
    assert gap.usable_average() is None
    assert gap.bounds_rub() == (None, None)
    assert gap.growth_ceiling_rub(shared=False) is None
    assert gap.growth_ceiling_rub(shared=True) is None
    fractional = parse_average_prices(
        {
            "Prices": {"AveragePrice": 73.2, "UpperPrice": 85.5, "BottomPrice": 62},
            "PricesInRub": {"AveragePrice": 51_600.5},
            "Distance": 705,
            "WithNDS": False,
        },
        from_city_id=3611,
        to_city_id=80,
        body_type="tent",
        weight_t=20,
        demo=True,
    )
    assert fractional.average_rub == 51_601
    assert fractional.average_rub_per_km == 73.2
    assert fractional.bounds_rub() == (43_710, 60_278)
    with_vat = parse_average_prices(
        {"PricesInRub": {"AveragePrice": 1000}, "WithNDS": True},
        from_city_id=3611,
        to_city_id=80,
        body_type="tent",
        weight_t=20,
        demo=True,
    )
    assert with_vat.source == "gap"
    assert with_vat.bounds_rub() == (None, None)
    no_distance = parse_average_prices(
        {
            "Prices": {"AveragePrice": 74, "UpperPrice": 119, "BottomPrice": 65},
            "PricesInRub": {"AveragePrice": 60_680},
            "WithNDS": False,
        },
        from_city_id=3611,
        to_city_id=80,
        body_type="tent",
        weight_t=20,
        demo=True,
    )
    assert no_distance.usable_average() == 60_680
    assert no_distance.bounds_rub() == (None, None)
    assert no_distance.average_ceiling_rub() == 60_680
    assert no_distance.growth_ceiling_rub(shared=False) == rubles(
        60_680 * markup_factor(DEFAULT_SOLO_CEILING_MARKUP_PCT)
    )
    assert no_distance.growth_ceiling_rub(shared=True) == 60_680
    only_upper = parse_average_prices(
        {
            "Prices": {"AveragePrice": 74, "UpperPrice": 119},
            "PricesInRub": {"AveragePrice": 60_680},
            "Distance": 820,
            "WithNDS": False,
        },
        from_city_id=3611,
        to_city_id=80,
        body_type="tent",
        weight_t=20,
        demo=True,
    )
    assert only_upper.bounds_rub() == (None, 97_580)
    spreads = provider.lane_quotes()
    assert mean_spread(spreads) is not None
    wide = provider.quote(from_city_id=3611, to_city_id=80, body_type="tent", weight_t=20)
    assert wide.spread_rub_per_km == 54
    assert wide.spread_rub_per_km > mean_spread(spreads)
    payload = average_prices_payload(from_city_id=3611, to_city_id=80, body_type="tent")
    assert payload["Tonnage"] == 20
    assert payload["WithNds"] is False
    assert payload["CarType"] == "tent"


def test_fixture_must_be_marked_demo() -> None:
    with pytest.raises(ValueError):
        FixtureRateProvider({"source": "average_prices", "vat_basis": "without_vat", "lanes": []})


def test_local_bus_stops_at_ten_dialogs_and_redelivers_one_message() -> None:
    bus = LocalBus(dialog_limit=10)
    for index in range(10):
        opened = bus.start(forwarder_id="Эксп1", carrier_id=f"ТК{index}", cargo_id=f"C{index}", title="ETK")
        assert opened is not None
    assert bus.start(forwarder_id="Эксп1", carrier_id="ТК-ещё", cargo_id="C-ещё", title="ETK") is None
    bus.close("local-1")
    reopened = bus.start(forwarder_id="Эксп1", carrier_id="ТК0", cargo_id="C0", title="ETK")
    assert reopened is not None and reopened.open
    side = LocalBus(dialog_limit=10)
    for index in range(10):
        assert side.start(forwarder_id=f"Эксп{index}", carrier_id="ТК1", cargo_id=f"C{index}", title="ETK")
    assert side.start(forwarder_id="Эксп-ещё", carrier_id="ТК1", cargo_id="C-ещё", title="ETK") is None
    conversation = side.find("Эксп0", "ТК1", "C0")
    assert conversation is not None
    first = side.send(
        conversation_id=conversation.conversation_id,
        sender="Эксп0",
        recipient="ТК1",
        text="раз",
        envelope={"type": "offer", "run": "r"},
        message_id="m-1",
    )
    again = side.send(
        conversation_id=conversation.conversation_id,
        sender="Эксп0",
        recipient="ТК1",
        text="раз",
        envelope={"type": "offer", "run": "r"},
        message_id="m-1",
    )
    assert again.redelivered is True
    assert again.message_id == first.message_id
    assert len(side.pending("ТК1")) == 1
    side.ack("m-1")
    assert side.pending("ТК1") == []
    assert side.check_agents(["ТК1"]) == {"ТК1": "online"}


def test_bad_envelope_is_ignored() -> None:
    assert parse("просто текст") is None
    assert parse("ETK/1 не json") is None
    assert parse('ETK/1 {"type": "offer"}') is None
    text = render("Груз", {"run": "r", "type": "offer"})
    assert parse(text) == {"run": "r", "type": "offer"}
    assert text.splitlines()[-1].startswith("ETK/1 ")


def test_generator_visibility_and_seed(scenario: Scenario) -> None:
    assert visibility_count(0, 2, 5) == 2
    assert visibility_count(1, 2, 5) == 5
    for roll in (0, 0.2, 0.5, 0.9, 1):
        assert 2 <= visibility_count(roll, 2, 5) <= 5
    provider = FixtureRateProvider.from_path(FIXTURE)
    horizon = scenario.clock_start + timedelta(days=20)

    def born(seed: int):
        generator = CargoGenerator(scenario, seed, provider, scenario.clock_start)
        return generator.pop_due(horizon)

    first = born(11)
    second = born(11)
    assert first
    assert [
        (cargo.cargo_id, cargo.origin, cargo.dest, cargo.created_at, cargo.visibility, cargo.weight_t)
        for cargo in first
    ] == [
        (cargo.cargo_id, cargo.origin, cargo.dest, cargo.created_at, cargo.visibility, cargo.weight_t)
        for cargo in second
    ]
    other = born(12)
    assert [(cargo.origin, cargo.dest, cargo.created_at, cargo.visibility) for cargo in other] != [
        (cargo.origin, cargo.dest, cargo.created_at, cargo.visibility) for cargo in first
    ]
    shared = 0
    companies = {company.company_id for company in scenario.companies}
    for cargo in first:
        assert cargo.channel == "private"
        assert not hasattr(cargo, "load_from")
        assert not hasattr(cargo, "load_to")
        if cargo.shared:
            shared += 1
            assert cargo.owner_company_id is None
            assert 2 <= len(cargo.visibility) <= 4
            assert len(set(cargo.visibility)) == len(cargo.visibility)
            assert set(cargo.visibility) <= companies
        else:
            assert cargo.visibility == (cargo.owner_company_id,)
        assert cargo.weight_t == 20
        assert cargo.volume_m3 == 82
        assert cargo.body_type == "tent"
        assert cargo.ladder is not None
        assert cargo.price_rub == cargo.ladder.start_rub
        quote = provider.quote(
            from_city_id=cargo.origin_city_id,
            to_city_id=cargo.dest_city_id,
            body_type="tent",
            weight_t=20,
        )
        average = quote.usable_average()
        assert average is not None
        if cargo.shared:
            assert cargo.price_rub == rubles(average)
            assert cargo.ladder.ceiling_rub == rubles(average)
        else:
            assert cargo.price_rub == rubles(average * markup_factor(scenario.cargo.solo_start_markup_pct))
            assert cargo.ladder.ceiling_rub == rubles(
                quote.average_ceiling_rub() * markup_factor(scenario.cargo.solo_ceiling_markup_pct)
            )
        assert cargo.source == "average_prices"
        assert cargo.demo is True
    assert shared > 0
    assert scenario.cargo.solo_start_markup_pct == DEFAULT_SOLO_START_MARKUP_PCT
    assert scenario.cargo.solo_ceiling_markup_pct == DEFAULT_SOLO_CEILING_MARKUP_PCT


def test_shared_claim_keeps_the_earliest_load_then_the_first_response() -> None:
    msk = timezone(timedelta(hours=3))
    later = datetime(2026, 11, 4, 6, tzinfo=msk)
    sooner = datetime(2026, 11, 3, 6, tzinfo=msk)
    asked = datetime(2026, 11, 2, 6, tzinfo=msk)
    same_time = [
        Claim("ТК3", later, asked),
        Claim("ТК1", later, asked),
    ]
    assert claim_winner(same_time).company_id == "ТК3"
    assert (
        claim_winner([Claim("ТК3", later, asked), Claim("ТК1", sooner, asked + timedelta(hours=1))]).company_id == "ТК1"
    )
    assert claim_winner([]) is None
