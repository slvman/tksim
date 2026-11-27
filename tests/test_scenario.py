from __future__ import annotations

from pathlib import Path

import pytest

from tksim.scenario import Scenario, ScenarioError, load_scenario

# Дорожные километры ATI.SU (trace.ati.su), проверено 2026-11-10. Ключ — (откуда, куда).
ROAD_KM = {
    ("msk", "nnov"): 435,
    ("msk", "kzn"): 830,
    ("msk", "sam"): 1089,
    ("msk", "vrn"): 514,
    ("msk", "rnd"): 1075,
    ("msk", "krd"): 1345,
    ("msk", "vlg"): 968,
    ("msk", "yar"): 267,
    ("nnov", "msk"): 424,
    ("nnov", "kzn"): 439,
    ("nnov", "sam"): 696,
    ("nnov", "vrn"): 732,
    ("nnov", "rnd"): 1294,
    ("nnov", "krd"): 1564,
    ("nnov", "vlg"): 989,
    ("nnov", "yar"): 376,
    ("kzn", "msk"): 830,
    ("kzn", "nnov"): 439,
    ("kzn", "sam"): 362,
    ("kzn", "vrn"): 1083,
    ("kzn", "rnd"): 1537,
    ("kzn", "krd"): 1804,
    ("kzn", "vlg"): 1042,
    ("kzn", "yar"): 773,
    ("sam", "msk"): 1089,
    ("sam", "nnov"): 700,
    ("sam", "kzn"): 362,
    ("sam", "vrn"): 944,
    ("sam", "rnd"): 1274,
    ("sam", "krd"): 1544,
    ("sam", "vlg"): 807,
    ("sam", "yar"): 1074,
    ("vrn", "msk"): 516,
    ("vrn", "nnov"): 732,
    ("vrn", "kzn"): 1083,
    ("vrn", "sam"): 944,
    ("vrn", "rnd"): 566,
    ("vrn", "krd"): 836,
    ("vrn", "vlg"): 576,
    ("vrn", "yar"): 780,
    ("rnd", "msk"): 1077,
    ("rnd", "nnov"): 1294,
    ("rnd", "kzn"): 1537,
    ("rnd", "sam"): 1275,
    ("rnd", "vrn"): 567,
    ("rnd", "krd"): 274,
    ("rnd", "vlg"): 474,
    ("rnd", "yar"): 1341,
    ("krd", "msk"): 1345,
    ("krd", "nnov"): 1564,
    ("krd", "kzn"): 1807,
    ("krd", "sam"): 1544,
    ("krd", "vrn"): 836,
    ("krd", "rnd"): 276,
    ("krd", "vlg"): 709,
    ("krd", "yar"): 1612,
    ("vlg", "msk"): 968,
    ("vlg", "nnov"): 989,
    ("vlg", "kzn"): 1042,
    ("vlg", "sam"): 807,
    ("vlg", "vrn"): 577,
    ("vlg", "rnd"): 473,
    ("vlg", "krd"): 709,
    ("vlg", "yar"): 1234,
    ("yar", "msk"): 268,
    ("yar", "nnov"): 375,
    ("yar", "kzn"): 773,
    ("yar", "sam"): 1074,
    ("yar", "vrn"): 780,
    ("yar", "rnd"): 1341,
    ("yar", "krd"): 1611,
    ("yar", "vlg"): 1234,
}

HOMES = (
    ("Эксп1", "forwarder", "msk", 3611),
    ("ТК1", "carrier", "msk", 3611),
    ("Эксп2", "forwarder", "yar", 290),
    ("ТК2", "carrier", "vlg", 36),
    ("Эксп3", "forwarder", "nnov", 135),
    ("ТК3", "carrier", "kzn", 80),
)

CITY_IDS = {
    "msk": 3611,
    "nnov": 135,
    "kzn": 80,
    "sam": 220,
    "vrn": 40,
    "rnd": 200,
    "krd": 120,
    "vlg": 36,
    "yar": 290,
}


def test_nine_cities_keep_ati_ids(scenario: Scenario) -> None:
    assert {city.sim_code: city.city_id for city in scenario.cities} == CITY_IDS
    assert all(city.timezone == "" for city in scenario.cities)
    assert len({city.name for city in scenario.cities}) == 9
    assert "spb" not in CITY_IDS
    assert all(city.sim_code != "spb" for city in scenario.cities)


def test_companies_and_trucks_stand_in_home_cities(scenario: Scenario) -> None:
    assert [
        (company.company_id, company.kind, company.home_city, company.home_city_id) for company in scenario.companies
    ] == list(HOMES)
    assert all(company.ati_id == "" for company in scenario.companies)
    assert len({company.color for company in scenario.companies}) == 6
    carriers = [company.company_id for company in scenario.companies if company.kind == "carrier"]
    assert len(scenario.trucks) == 15
    for carrier in carriers:
        own = [truck for truck in scenario.trucks if truck.company_id == carrier]
        assert len(own) == 5
        assert {truck.home_city for truck in own} == {
            next(c.home_city for c in scenario.companies if c.company_id == carrier)
        }
        assert {truck.home_city_id for truck in own} == {
            next(c.home_city_id for c in scenario.companies if c.company_id == carrier)
        }
        assert {truck.body_type for truck in own} == {"tent"}
        assert {truck.capacity_t for truck in own} == {20}
        assert {truck.volume_m3 for truck in own} == {82}
    assert [truck.truck_id for truck in scenario.trucks if truck.company_id == "ТК1"] == [
        "ТК1-1",
        "ТК1-2",
        "ТК1-3",
        "ТК1-4",
        "ТК1-5",
    ]
    homes = {company.home_city for company in scenario.companies}
    assert homes == {"msk", "yar", "vlg", "nnov", "kzn"}
    assert next(c.home_city for c in scenario.companies if c.company_id == "Эксп2") == "yar"
    assert next(c.home_city for c in scenario.companies if c.company_id == "ТК2") == "vlg"


def test_lane_matrix_keeps_directed_ati_road_km(scenario: Scenario) -> None:
    codes = [city.sim_code for city in scenario.cities]
    assert set(codes) == {origin for origin, _dest in ROAD_KM}
    pairs = 0
    asymmetric = 0
    for origin in codes:
        for dest in codes:
            if origin == dest:
                continue
            pairs += 1
            forward = scenario.lane(origin, dest)
            assert forward.source == "scenario"
            assert forward.km == ROAD_KM[(origin, dest)]
            if forward.km != scenario.lane(dest, origin).km:
                asymmetric += 1
    assert pairs == 72
    assert asymmetric == 26


def test_phase_zero_parameters_match_the_mvp(scenario: Scenario) -> None:
    assert scenario.speed.presets == {60, 600, 1200, 2400, 3600}
    assert scenario.speed.default_local == 60
    assert scenario.speed.default_panda == 60
    assert scenario.speed.local_only == {3600}
    assert scenario.speed_kmh == 70
    assert not hasattr(scenario, "load_hours")
    assert not hasattr(scenario, "unload_hours")
    assert scenario.load_unload_hours == 2
    # Фикстура тестов логики держит порожний как 0,80 от логической ₽/км, уже абсолютом у каждой ТК.
    empty = {c.company_id: c.empty_cost_rub_per_km for c in scenario.companies if c.kind == "carrier"}
    assert empty == {
        "ТК1": pytest.approx(0.8 * 10_000 / 830),
        "ТК2": pytest.approx(0.8 * 10_000 / 830),
        "ТК3": pytest.approx(0.8 * 10_000 / 830),
    }
    assert not hasattr(scenario, "empty_cost_rub_per_km")
    assert scenario.flags.subcontract is False
    assert scenario.flags.reposition_empty is False
    policy = scenario.policy
    assert policy.margin_pct == 15
    assert policy.margin_floor_pct == 10
    assert policy.margin_lift_max_pct == 20
    assert policy.fanout_local == 5
    assert policy.fanout_panda == 3
    assert policy.cancel_rating_penalty == 1.0
    assert policy.delivery_rating_increment == 1.0
    assert not hasattr(policy, "home_min_profit_pct")
    assert not hasattr(policy, "return_min_profit_pct")
    assert not hasattr(policy, "round_min_profit_pct")
    assert not hasattr(policy, "instant_accept_profit_pct")
    assert "home_min_profit_pct =" not in scenario.path.read_text(encoding="utf-8")
    assert policy.carrier_offer_window_min == 0
    assert policy.carrier_offer_window_max == 20
    assert policy.open_dialogs_max == 10
    assert policy.forwarder_collect_min == 30
    assert not hasattr(policy, "hold_min")
    assert not hasattr(policy, "cost_factor")
    assert policy.forwarder_deal_wait_min == 20
    assert policy.forwarder_deal_wait_floor_real_s == 10
    assert policy.carrier_stall_max_min == 40
    assert policy.carrier_stall_floor_real_s == 20
    assert scenario.cargo.carrier_per_day == 2
    assert scenario.cargo.forwarder_per_day == 3
    assert scenario.cargo.weight_t == 20
    assert scenario.cargo.volume_m3 == 82
    assert not hasattr(scenario.cargo, "load_window_days_min")
    assert not hasattr(scenario.cargo, "load_window_days_max")
    assert scenario.cargo.ladder_step_hours == 1
    assert scenario.cargo.unclaimed_raise_pct == 5
    assert scenario.cargo.solo_start_markup_pct == 15
    assert scenario.cargo.solo_ceiling_markup_pct == 10
    assert not hasattr(scenario.cargo, "unclaimed_raise_max_carrier_pct")
    assert not hasattr(scenario.cargo, "unclaimed_raise_max_group_pct")
    text = scenario.path.read_text(encoding="utf-8")
    assert "ladder_step_hours" not in text
    assert "unclaimed_raise_pct" not in text
    assert "solo_start_markup_pct" not in text
    assert "solo_ceiling_markup_pct" not in text
    assert "unclaimed_raise_max_carrier_pct" not in text
    assert "unclaimed_raise_max_group_pct" not in text
    assert (scenario.cargo.shared_min, scenario.cargo.shared_max) == (2, 4)
    assert scenario.cargo.expire_days == 7
    assert {company.company_id: company.fixed_cost_rub_per_month for company in scenario.companies} == {
        "Эксп1": 600_000,
        "ТК1": 600_000,
        "Эксп2": 600_000,
        "ТК2": 600_000,
        "Эксп3": 600_000,
        "ТК3": 600_000,
    }


def test_scenario_file_has_no_secrets_and_hash_is_stable() -> None:
    text = load_scenario().path.read_text(encoding="utf-8").lower()
    for banned in ("token", "secret", "bearer", "password"):
        assert banned not in text
    assert load_scenario().scenario_hash == load_scenario().scenario_hash


def _policy_variant(tmp_path, old: str, new: str):
    from tksim.scenario import scenario_path

    text = scenario_path().read_text(encoding="utf-8")
    assert old in text
    path = tmp_path / "scenario.toml"
    path.write_text(text.replace(old, new), encoding="utf-8")
    return path


def test_old_raise_ceiling_keys_in_the_scenario_are_ignored(tmp_path) -> None:
    text = load_scenario().path.read_text(encoding="utf-8")
    extra = "unclaimed_raise_max_carrier_pct = 20\nunclaimed_raise_max_group_pct = 40\n"
    path = tmp_path / "old-ceilings.toml"
    path.write_text(text.replace("expire_days = 7\n", "expire_days = 7\n" + extra), encoding="utf-8")
    cargo = load_scenario(path).cargo
    assert cargo.unclaimed_raise_pct == 5
    assert cargo.solo_start_markup_pct == 15
    assert cargo.solo_ceiling_markup_pct == 10
    assert not hasattr(cargo, "unclaimed_raise_max_carrier_pct")
    assert not hasattr(cargo, "unclaimed_raise_max_group_pct")


def test_old_carrier_threshold_keys_are_ignored(tmp_path) -> None:
    text = load_scenario().path.read_text(encoding="utf-8")
    extra = (
        "home_min_profit_pct = 1\nreturn_min_profit_pct = 1\nround_min_profit_pct = 1\ninstant_accept_profit_pct = 1\n"
    )
    path = tmp_path / "old-threshold.toml"
    path.write_text(text.replace("fanout_panda = 3\n", "fanout_panda = 3\n" + extra), encoding="utf-8")
    policy = load_scenario(path).policy
    assert not hasattr(policy, "home_min_profit_pct")
    assert not hasattr(policy, "instant_accept_profit_pct")


def test_old_scenario_without_booking_timeouts_loads_with_defaults(tmp_path) -> None:
    lines = [
        line
        for line in load_scenario().path.read_text(encoding="utf-8").splitlines()
        if not line.startswith(("forwarder_deal_wait", "carrier_stall"))
    ]
    at = lines.index("next_round_hours = 2") + 1
    lines[at:at] = ["hold_min = 60", "hold_floor_real_s = 40"]
    path = tmp_path / "old.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    policy = load_scenario(path).policy
    assert policy.forwarder_deal_wait_min == 20
    assert policy.forwarder_deal_wait_floor_real_s == 10
    assert policy.carrier_stall_max_min == 40
    assert policy.carrier_stall_floor_real_s == 20


def test_booking_timeouts_are_validated(tmp_path) -> None:
    import pytest

    from tksim.scenario import ScenarioError

    for old, new in (
        ("forwarder_deal_wait_min = 20", "forwarder_deal_wait_min = 0"),
        ("carrier_stall_max_min = 40", 'carrier_stall_max_min = "40"'),
        ("carrier_stall_floor_real_s = 20", "carrier_stall_floor_real_s = -1"),
    ):
        with pytest.raises(ScenarioError):
            load_scenario(_policy_variant(tmp_path, old, new))
    path = _policy_variant(tmp_path, "carrier_stall_max_min = 40", "carrier_stall_max_min = 90")
    assert load_scenario(path).policy.carrier_stall_max_min == 90


def test_start_trucks_is_random_by_default_and_validated(tmp_path) -> None:
    import pytest

    from tksim.scenario import ScenarioError

    assert load_scenario().policy.start_trucks == "random"
    line = 'start_trucks = "random"'
    assert load_scenario(_policy_variant(tmp_path, line, 'start_trucks = "home"')).policy.start_trucks == "home"
    assert load_scenario(_policy_variant(tmp_path, line, "")).policy.start_trucks == "random"
    for bad in ('start_trucks = "everywhere"', "start_trucks = 1", 'start_trucks = "Home"'):
        with pytest.raises(ScenarioError):
            load_scenario(_policy_variant(tmp_path, line, bad))


@pytest.mark.parametrize("setting,expected", [("", 1.0), ("0", 0.0), ("0.25", 0.25), ("2", 2.0)])
def test_delivery_rating_increment_from_scenario(tmp_path: Path, setting: str, expected: float) -> None:
    replacement = f"delivery_rating_increment = {setting}" if setting else ""
    scenario = load_scenario(_policy_variant(tmp_path, "delivery_rating_increment = 1", replacement))
    assert scenario.policy.delivery_rating_increment == expected
    assert all(company.policy.delivery_rating_increment == expected for company in scenario.companies)


@pytest.mark.parametrize(
    ("line", "field"),
    [
        ("carrier_per_day = 2.0", "carrier_per_day"),
        ("forwarder_per_day = 3.0", "forwarder_per_day"),
        ("shared_per_day = 4.0", "shared_per_day"),
    ],
)
def test_daily_cargo_rate_zero_loads_and_negative_does_not(tmp_path: Path, line: str, field: str) -> None:
    zero = load_scenario(_policy_variant(tmp_path, line, f"{field} = 0"))
    assert getattr(zero.cargo, field) == 0
    with pytest.raises(ScenarioError, match=field):
        load_scenario(_policy_variant(tmp_path, line, f"{field} = -1"))


@pytest.mark.parametrize("bad", ["-1", "nan", "inf", "-inf", "true", '"0.5"'])
def test_delivery_rating_increment_scenario_rejects_invalid_values(tmp_path: Path, bad: str) -> None:
    path = _policy_variant(tmp_path, "delivery_rating_increment = 1", f"delivery_rating_increment = {bad}")
    with pytest.raises(ScenarioError, match="delivery_rating_increment"):
        load_scenario(path)
