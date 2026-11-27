"""Процент автоповышения цены, пока груз не взяли, и потолок средних ставок ATI."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.cargo.ladder import (
    DEFAULT_UNCLAIMED_RAISE_PCT,
    FIXED_STEP_PCT,
    make_ladder,
    raise_step_pct,
)
from tksim.cargo.model import Cargo
from tksim.rates.provider import GapRateProvider, RateProvider
from tksim.rates.quote import RateQuote
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.web.session import LiveSession
from tksim.world.engine import WorldEngine

# Выше любой ступени этих тестов: шаг виден целиком, потолок его не обрезает.
OPEN = 1_000_000


def test_default_step_stops_at_the_solo_ceiling_until_a_higher_cap_is_set() -> None:
    assert DEFAULT_UNCLAIMED_RAISE_PCT == FIXED_STEP_PCT == 5
    former = make_ladder(10_000, 5)
    band = make_ladder(10_000, 2.5, ceiling_rub=OPEN)
    flat = make_ladder(10_000, 0, ceiling_rub=OPEN)
    shared = make_ladder(10_000, 5, shared=True)
    assert former.start_rub == 11_500
    assert former.ceiling_rub == 11_000
    assert shared.start_rub == shared.ceiling_rub == 10_000
    assert raise_step_pct(5, 5) == 5
    assert raise_step_pct(2.5, 5) == 2.5
    assert raise_step_pct(0, 5) == 0
    assert former.price_after(1) == former.start_rub
    assert former.price_after(9) == former.start_rub
    assert band.price_after(1) - band.start_rub == 250
    assert flat.price_after(1) == flat.start_rub
    assert shared.price_after(9) == shared.start_rub
    # Бывшие 5 % становятся введённым процентом средней. Потолок выше средней — шаг не обрезается.
    assert raise_step_pct(5, 8) == 8
    assert former.price_after(1, step_pct=8, ceiling_rub=OPEN) - former.start_rub == 800
    assert raise_step_pct(2, 10) == 4
    assert raise_step_pct(5, 0) == 0


def _cargo(
    now,
    ladder,
    cargo_id: str,
    *,
    state: str = "new",
    owner: str | None = "Эксп1",
    shared: bool = False,
    visibility: tuple[str, ...] | None = None,
) -> Cargo:
    if visibility is None:
        visibility = (owner,) if owner is not None else ("ТК1",)
    return Cargo(
        cargo_id=cargo_id,
        owner_company_id=owner,
        visibility=visibility,
        shared=shared,
        channel="private",
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        weight_t=20.0,
        body_type="tent",
        created_at=now,
        price_rub=ladder.start_rub,
        source="average_prices",
        vat_basis="without_vat",
        demo=True,
        ladder=ladder,
        state=state,
    )


def _ati(
    *,
    average_rub: float | None = 10_000,
    average_rub_per_km: float | None = 10_000,
    upper_rub_per_km: float | None = OPEN,
    bottom_rub_per_km: float | None = 1,
    distance_km: float | None = 1,
    source: str = "average_prices",
) -> RateProvider:
    """Снимок одной пары. Потолок — max(средняя, верх ₽/км × км). Низ разброса в него не входит."""
    return _FixedRates(
        RateQuote(
            from_city_id=3611,
            to_city_id=80,
            body_type="tent",
            tonnage_t=20.0,
            weight_t=20.0,
            vat_basis="without_vat",
            source=source,
            average_rub=average_rub,
            average_rub_per_km=average_rub_per_km,
            upper_rub_per_km=upper_rub_per_km,
            bottom_rub_per_km=bottom_rub_per_km,
            distance_km=distance_km,
            demo=True,
        )
    )


class _FixedRates(RateProvider):
    def __init__(self, quote: RateQuote) -> None:
        self._quote = quote

    def quote(self, **_kwargs: object) -> RateQuote:
        return self._quote


def quoted_ceiling(engine: WorldEngine, ceiling: float) -> RateProvider:
    """Потолок роста для теста логики: только верх средних, без средней в рублях.

    Средней для ценности города нет — сдвиг остаётся 0, как при пустом снимке.
    Потоки грузов выключены, чтобы рынок не мешал одному грузу теста.
    """
    cargo = engine.scenario.cargo
    engine.scenario = replace(
        engine.scenario,
        cargo=replace(cargo, carrier_per_day=0, forwarder_per_day=0, shared_per_day=0),
    )
    return _ati(
        average_rub=None,
        average_rub_per_km=None,
        upper_rub_per_km=ceiling,
        bottom_rub_per_km=None,
        distance_km=1,
        source="gap",
    )


def _sim(engine: WorldEngine, provider: RateProvider | None = None) -> WorldSim:
    """Потоки грузов выключены: в прогоне только грузы, которые тест положил сам."""
    cargo = engine.scenario.cargo
    engine.scenario = replace(
        engine.scenario,
        cargo=replace(cargo, carrier_per_day=0, forwarder_per_day=0, shared_per_day=0),
    )
    return WorldSim(engine, _ati() if provider is None else provider, seed=1)


def _set(engine: WorldEngine, **cargo) -> None:
    engine.scenario = replace(engine.scenario, cargo=replace(engine.scenario.cargo, **cargo))


def test_default_percent_keeps_the_previous_ruble_step(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    ladders = {
        5: make_ladder(10_000, 5, ceiling_rub=OPEN),
        2.5: make_ladder(10_000, 2.5, ceiling_rub=OPEN),
        0: make_ladder(10_000, 0, ceiling_rub=OPEN),
    }
    cargos = {pct: _cargo(now, ladder, f"C-{pct}") for pct, ladder in ladders.items()}
    sim.cargos.update(cargos)
    engine.clock.jump_to(now + timedelta(hours=1))
    sim._refresh()
    for pct, ladder in ladders.items():
        assert cargos[pct].price_rub == ladder.price_after(1)


def test_changed_percent_changes_the_next_step_by_that_amount(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=8)
    sim = _sim(engine)
    now = engine.clock.now
    former = make_ladder(10_000, 5)
    narrow = make_ladder(10_000, 2)
    open_cargo = _cargo(now, former, "C-OPEN")
    band = _cargo(now, narrow, "C-BAND")
    taken = _cargo(now, former, "C-TAKEN", state="assigned")
    sim.cargos.update({cargo.cargo_id: cargo for cargo in (open_cargo, band, taken)})
    engine.clock.jump_to(now + timedelta(hours=1))
    sim._refresh()
    assert open_cargo.price_rub == former.start_rub + 10_000 * 8 / 100
    assert band.price_rub == narrow.start_rub + 10_000 * 2 * 8 / 5 / 100
    assert taken.price_rub == former.start_rub


def test_assigned_cargo_does_not_rise_further(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=8)
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)
    cargo = _cargo(now, ladder, "C-LIVE")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=1))
    sim._refresh()
    risen = cargo.price_rub
    assert risen == ladder.start_rub + 800
    cargo.state = "assigned"
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert cargo.price_rub == risen


def test_zero_percent_does_not_raise(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=0)
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)
    cargo = _cargo(now, ladder, "C-FLAT")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert cargo.price_rub == ladder.start_rub


def test_ati_ceiling_caps_the_unclaimed_price(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=20)
    peak = 11_000
    ceiling = 12_100
    sim = _sim(engine, _ati(upper_rub_per_km=peak))
    now = engine.clock.now
    ladder = make_ladder(10_000, 5, ceiling_rub=ceiling)
    cargo = _cargo(now, ladder, "C-CAP")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=1))
    sim._refresh()
    assert cargo.price_rub == ceiling
    engine.clock.jump_to(now + timedelta(hours=4))
    sim._refresh()
    assert cargo.price_rub == ceiling


def test_lower_ceiling_does_not_cut_a_price_that_already_rose(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)
    cargo = _cargo(now, ladder, "C-KEEP")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=2))
    sim._refresh()
    assert cargo.price_rub == ladder.start_rub + 1_000
    sim.provider = _ati(upper_rub_per_km=10_000)
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert cargo.price_rub == ladder.start_rub + 1_000


def test_live_percent_changes_preserve_prices_and_journal(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "history.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        now = session.engine.clock.now
        cargo = _cargo(now, make_ladder(10_000, 5), "C-HISTORY")
        session.sim.add_cargo(cargo)
        settings = client.get("/api/settings").json()
        # Higher/lower steps, a disabled interval and resuming the original step.
        for hour, pct, expected in [(2, 5, 12_500), (3, 8, 13_300), (5, 0, 13_300), (6, 2, 13_500), (7, 5, 14_000)]:
            previous = cargo.price_rub
            settings["cargo"]["unclaimed_raise_pct"] = pct
            saved = client.post("/api/settings", json=settings)
            assert saved.status_code == 200, saved.text
            session.sim._refresh()
            assert cargo.price_rub == previous
            session.engine.clock.jump_to(now + timedelta(hours=hour))
            session.sim._refresh()
            session._capture()  # Publishing clears sim.price_raises; it cannot hold the baseline.
            assert cargo.price_rub == expected
            session.sim._refresh()
            assert not session.sim.price_raises

        rows = [
            row
            for row in session.journal
            if row["detail"].get("cargo_id") == cargo.cargo_id and "previous_price_rub" in row["detail"]
        ]
        assert [(row["sim_at"], row["detail"]["previous_price_rub"], row["detail"]["price_rub"]) for row in rows] == [
            ((now + timedelta(hours=hour)).isoformat(), before, after)
            for hour, before, after in [
                (1, 11_500, 12_000),
                (2, 12_000, 12_500),
                (3, 12_500, 13_300),
                (6, 13_300, 13_500),
                (7, 13_500, 14_000),
            ]
        ]
        assert cargo.updated_at == now + timedelta(hours=7)


def test_a_quote_that_appears_later_does_not_replay_elapsed_steps(engine: WorldEngine) -> None:
    sim = _sim(engine, GapRateProvider())
    now = engine.clock.now
    cargo = _cargo(now, make_ladder(10_000, 5), "C-CAP-HISTORY")
    sim.add_cargo(cargo)
    engine.clock.jump_to(now + timedelta(hours=4))
    sim._refresh()
    assert cargo.price_rub == cargo.ladder.start_rub
    sim.price_raises.clear()
    sim.provider = _ati()
    engine.clock.jump_to(now + timedelta(hours=5))
    sim._refresh()
    assert cargo.price_rub == cargo.ladder.start_rub + 500
    assert [(row.previous_rub, row.price_rub, row.sim_at) for row in sim.price_raises] == [
        (cargo.ladder.start_rub, cargo.ladder.start_rub + 500, now + timedelta(hours=5))
    ]


@pytest.mark.parametrize("batched", [False, True])
def test_fractional_steps_keep_original_rounding(engine: WorldEngine, batched: bool) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_001, 2.345, ceiling_rub=OPEN)
    cargo = _cargo(now, ladder, "C-FRACTIONAL")
    sim.add_cargo(cargo)
    for hour in [8] if batched else range(1, 9):
        engine.clock.jump_to(now + timedelta(hours=hour))
        sim._refresh()
        assert cargo.price_rub == ladder.price_after(hour)
    raises = [row for row in sim.price_raises if row.cargo_id == cargo.cargo_id]
    assert [(row.previous_rub, row.price_rub) for row in raises] == [
        (ladder.price_after(hour - 1), ladder.price_after(hour)) for hour in range(1, 9)
    ]


@pytest.mark.parametrize("old_interval,new_interval", [(1, 2), (2, 1)])
def test_live_interval_change_rebases_processed_steps(
    engine: WorldEngine, old_interval: int, new_interval: int
) -> None:
    _set(engine, ladder_step_hours=old_interval)
    sim = _sim(engine)
    now = engine.clock.now
    cargo = _cargo(now, make_ladder(10_000, 5), "C-INTERVAL")
    sim.add_cargo(cargo)
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    previous = cargo.price_rub
    sim.price_raises.clear()
    _set(engine, ladder_step_hours=new_interval)
    assert sim._next_price_at() == now + timedelta(hours=4)
    sim._refresh()
    assert cargo.price_rub == previous
    assert not sim.price_raises
    engine.clock.jump_to(now + timedelta(hours=4))
    sim._refresh()
    assert cargo.price_rub == previous + 500
    assert [(row.previous_rub, row.price_rub, row.sim_at) for row in sim.price_raises] == [
        (previous, previous + 500, now + timedelta(hours=4))
    ]


def test_saved_percent_is_system_wide_and_negative_is_not_stored(tmp_path: Path) -> None:
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "raise.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        body = client.get("/api/settings").json()
        assert body["cargo"]["unclaimed_raise_pct"] == 5
        assert body["cargo"]["solo_start_markup_pct"] == 15
        assert body["cargo"]["solo_ceiling_markup_pct"] == 10
        assert "unclaimed_raise_max_carrier_pct" not in body["cargo"]
        assert "unclaimed_raise_max_group_pct" not in body["cargo"]
        session = client.app.state.session
        broken = json.loads(json.dumps(body))
        broken["cargo"]["unclaimed_raise_pct"] = -1
        denied = client.post("/api/settings", json=broken)
        assert denied.status_code == 422
        assert "не взяли" in denied.json()["detail"]
        assert not path.exists()
        assert session.engine.scenario.cargo.unclaimed_raise_pct == 5
        body["cargo"]["unclaimed_raise_pct"] = 8
        body["cargo"]["solo_start_markup_pct"] = 20
        body["cargo"]["solo_ceiling_markup_pct"] = 5
        body["cargo"]["unclaimed_raise_max_carrier_pct"] = 12
        body["cargo"]["unclaimed_raise_max_group_pct"] = 25
        saved = client.post("/api/settings", json=body)
        assert saved.status_code == 200, saved.text
        assert saved.json()["cargo"]["unclaimed_raise_pct"] == 8
        assert saved.json()["cargo"]["solo_start_markup_pct"] == 20
        assert saved.json()["cargo"]["solo_ceiling_markup_pct"] == 5
        assert "unclaimed_raise_max_carrier_pct" not in saved.json()["cargo"]
        assert "unclaimed_raise_max_group_pct" not in saved.json()["cargo"]
        assert session.engine.scenario.cargo.unclaimed_raise_pct == 8
        assert session.engine.scenario.cargo.solo_start_markup_pct == 20
        assert session.engine.scenario.cargo.solo_ceiling_markup_pct == 5
        assert not hasattr(session.engine.scenario.cargo, "unclaimed_raise_max_carrier_pct")
        assert not hasattr(session.engine.scenario.cargo, "unclaimed_raise_max_group_pct")
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["cargo"]["unclaimed_raise_pct"] == 8
        assert stored["cargo"]["solo_start_markup_pct"] == 20
        assert stored["cargo"]["solo_ceiling_markup_pct"] == 5
        assert "unclaimed_raise_max_carrier_pct" not in stored["cargo"]
        assert "unclaimed_raise_max_group_pct" not in stored["cargo"]
        now = session.engine.clock.now
        ladder = make_ladder(10_000, 5)
        cargo = _cargo(now, ladder, "C-API")
        session.sim.cargos[cargo.cargo_id] = cargo
        session.engine.clock.jump_to(now + timedelta(hours=1))
        session.sim._refresh()
        assert cargo.price_rub == ladder.start_rub + 800

        page = client.get("/settings").text
        cargo_html = page[page.index('id="sec-cargo"') : page.index('id="sec-dialogs"')]
        move_html = page[page.index('id="sec-move"') : page.index('id="sec-cargo"')]
        assert "Повышение за шаг, пока груз не взяли" in cargo_html
        assert "Наценка соло к средней ATI" in cargo_html
        assert "Наценка потолка соло к макс. ATI" in cargo_html
        assert "максимальной ставки ATI" in cargo_html
        assert "Максимум, прямой груз ТК" not in page
        assert "Максимум, экспедитор или группа" not in page
        assert "unclaimed_raise_max_carrier_pct" not in page
        assert "unclaimed_raise_max_group_pct" not in page
        assert "unclaimed_raise_pct" not in move_html
        assert "solo_start_markup_pct" not in move_html
        for key in body["movement"]:
            assert f'data-key="movement.{key}"' in move_html
        tag = re.search(r'<input id="unclaimed-raise"[^>]*>', page)
        assert tag is not None
        assert 'min="0"' in tag.group(0)
        assert "max=" not in tag.group(0)
        start_tag = re.search(r'<input id="solo-start-markup"[^>]*>', page)
        cap_tag = re.search(r'<input id="solo-ceiling-markup"[^>]*>', page)
        assert start_tag is not None and cap_tag is not None
        assert 'min="0"' in start_tag.group(0) and 'min="0"' in cap_tag.group(0)
        company = client.get("/company/ТК1/settings").text
        assert "unclaimed_raise_pct" not in company
        assert "solo_start_markup_pct" not in company
        assert "solo_ceiling_markup_pct" not in company
        assert "unclaimed_raise_max_carrier_pct" not in company
        assert "unclaimed_raise_max_group_pct" not in company


def test_settings_file_without_the_keys_keeps_today(tmp_path: Path) -> None:
    path = tmp_path / "system_settings.json"
    app = create_app(db_path=tmp_path / "old.sqlite", seed=4, autostart=False, settings_path=path)
    with TestClient(app) as client:
        body = client.get("/api/settings").json()
    body["cargo"]["unclaimed_raise_max_carrier_pct"] = 20
    body["cargo"]["unclaimed_raise_max_group_pct"] = 40
    body["cargo"]["unclaimed_raise_max_pct"] = 99
    del body["cargo"]["unclaimed_raise_pct"]
    del body["cargo"]["solo_start_markup_pct"]
    del body["cargo"]["solo_ceiling_markup_pct"]
    path.write_text(json.dumps(body), encoding="utf-8")
    fresh = LiveSession(tmp_path / "again.sqlite", seed=1, settings_path=path)
    try:
        assert fresh.engine.scenario.cargo.unclaimed_raise_pct == 5
        assert fresh.engine.scenario.cargo.solo_start_markup_pct == 15
        assert fresh.engine.scenario.cargo.solo_ceiling_markup_pct == 10
        assert not hasattr(fresh.engine.scenario.cargo, "unclaimed_raise_max_carrier_pct")
        assert not hasattr(fresh.engine.scenario.cargo, "unclaimed_raise_max_group_pct")
        assert "unclaimed_raise_max_carrier_pct" not in fresh.system.to_dict()["cargo"]
        assert "unclaimed_raise_max_group_pct" not in fresh.system.to_dict()["cargo"]
    finally:
        fresh.close()


def test_solo_and_shared_use_different_ati_ceilings(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=40)
    # Верх 11 000 ₽/км × 1 км. Низ разброса 50 000 в потолок не входит.
    peak = 11_000
    solo_cap = 12_100
    sim = _sim(engine, _ati(upper_rub_per_km=peak, bottom_rub_per_km=50_000))
    now = engine.clock.now
    solo = make_ladder(10_000, 5, ceiling_rub=solo_cap)
    lot_ladder = make_ladder(10_000, 5, shared=True)
    direct = _cargo(now, solo, "C-TK", owner="ТК1")
    forwarder = _cargo(now, solo, "C-EXP", owner="Эксп1")
    lot = _cargo(now, lot_ladder, "C-LOT", owner=None, shared=True, visibility=("ТК1", "Эксп1"))
    sim.cargos.update({item.cargo_id: item for item in (direct, forwarder, lot)})
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert [direct.price_rub, forwarder.price_rub] == [solo_cap, solo_cap]
    assert lot.price_rub == 10_000


def test_solo_markups_come_from_settings_and_shared_stays_at_average(engine: WorldEngine) -> None:
    _set(engine, solo_start_markup_pct=0, solo_ceiling_markup_pct=0, unclaimed_raise_pct=40)
    peak = 11_000
    sim = _sim(engine, _ati(upper_rub_per_km=peak, bottom_rub_per_km=50_000))
    now = engine.clock.now
    solo = make_ladder(10_000, 5, start_markup_pct=0, ceiling_markup_pct=0)
    lot = make_ladder(10_000, 5, shared=True, start_markup_pct=40, ceiling_markup_pct=40)
    assert solo.start_rub == 10_000
    assert lot.start_rub == lot.ceiling_rub == 10_000
    direct = _cargo(now, solo, "C-TK", owner="ТК1")
    shared = _cargo(now, lot, "C-LOT", owner=None, shared=True, visibility=("ТК1", "Эксп1"))
    sim.cargos.update({direct.cargo_id: direct, shared.cargo_id: shared})
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert direct.price_rub == peak
    assert shared.price_rub == 10_000


def test_ceiling_is_the_max_average_not_the_direction_band(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=40)
    # Average 100 ₽/км × 100 км = 10 000. Верх средних 80 × 100 = 8 000 — ниже средней.
    # Низ разброса 200 × 100 = 20 000: это край графика «Направления», не потолок роста.
    sim = _sim(
        engine,
        _ati(
            average_rub=10_000,
            average_rub_per_km=100,
            upper_rub_per_km=80,
            bottom_rub_per_km=200,
            distance_km=100,
        ),
    )
    now = engine.clock.now
    cargo = _cargo(now, make_ladder(10_000, 5), "C-BAND")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=3))
    sim._refresh()
    assert cargo.price_rub == 11_500


def test_missing_per_km_uses_the_published_average(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=40)
    sim = _sim(
        engine,
        _ati(
            average_rub=10_000,
            average_rub_per_km=None,
            upper_rub_per_km=None,
            bottom_rub_per_km=None,
            distance_km=None,
        ),
    )
    now = engine.clock.now
    cargo = _cargo(now, make_ladder(10_000, 5), "C-RUB")
    sim.cargos[cargo.cargo_id] = cargo
    engine.clock.jump_to(now + timedelta(hours=5))
    sim._refresh()
    assert cargo.price_rub == 11_500


def test_missing_ati_does_not_invent_a_per_km_rate(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=40)
    sim = _sim(
        engine,
        _ati(
            average_rub=None,
            average_rub_per_km=None,
            upper_rub_per_km=None,
            bottom_rub_per_km=None,
            distance_km=None,
            source="gap",
        ),
    )
    now = engine.clock.now
    solo = make_ladder(10_000, 5)
    lot = make_ladder(10_000, 5, shared=True)
    cargos = (
        _cargo(now, solo, "C-TK", owner="ТК1"),
        _cargo(now, lot, "C-LOT", owner=None, shared=True, visibility=("ТК1", "Эксп1")),
    )
    sim.cargos.update({item.cargo_id: item for item in cargos})
    engine.clock.jump_to(now + timedelta(hours=5))
    sim._refresh()
    assert sim._ati_price_ceiling(cargos[0]) is None
    assert sim._ati_price_ceiling(cargos[1]) is None
    assert [item.price_rub for item in cargos] == [solo.start_rub, lot.start_rub]
    assert sim.price_raises == []


def test_missing_ati_does_not_raise_any_cargo(engine: WorldEngine) -> None:
    _set(engine, unclaimed_raise_pct=40)
    sim = _sim(engine, GapRateProvider())
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)
    cargos = (
        _cargo(now, ladder, "C-TK", owner="ТК1"),
        _cargo(now, ladder, "C-EXP", owner="Эксп1"),
        _cargo(now, ladder, "C-LOT", owner=None, shared=True, visibility=("ТК1", "Эксп1")),
    )
    sim.cargos.update({item.cargo_id: item for item in cargos})
    engine.clock.jump_to(now + timedelta(hours=5))
    sim._refresh()
    assert [item.price_rub for item in cargos] == [ladder.start_rub, ladder.start_rub, ladder.start_rub]
    assert sim.price_raises == []
