"""Страницы настроек после редизайна: форма покрывает весь API, значения сценария отдельно."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from tksim.web.app import create_app

META = {"id", "name", "kind", "companies", "cities", "fleet_pending"}


def _app(tmp_path: Path, db: str = "web.sqlite"):
    return create_app(
        db_path=tmp_path / db,
        seed=4,
        autostart=False,
        settings_path=tmp_path / "system.json",
        company_settings_path=tmp_path / "companies.json",
    )


def _keys(html: str) -> set[str]:
    return set(re.findall(r'data-key="([^"]+)"', html))


def _flat(payload: dict[str, Any], prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for key, value in payload.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            keys |= _flat(value, f"{path}.")
        else:
            keys.add(path)
    return keys


def test_system_form_covers_every_setting_and_loads_the_kit(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        page = client.get("/settings").text
        model = client.get("/model").text
        # POST требует все поля: поле, потерянное в разметке, ломает сохранение.
        # Раздел agent правится на странице модели, остальное — на /settings.
        assert _keys(model) == _flat(client.get("/api/model/settings").json())
        assert _keys(page) == _flat(client.get("/api/settings").json()) - _keys(model)
        assert not _keys(page) & _keys(model)
        assert model.index("/static/settings-kit.js") < model.index("/static/model.js")
        assert "/static/settings.css" in page
        assert page.index("/static/settings-kit.js") < page.index("/static/settings.js")
        assert 'id="set-nav"' in page
        assert 'data-act="save"' in page and 'data-act="revert"' in page and 'data-act="scenario"' in page
        for asset in ("/static/settings.css", "/static/settings-kit.js", "/static/settings.js"):
            assert client.get(asset).status_code == 200


def test_company_form_covers_carrier_fields_and_marks_carrier_only_inputs(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        page = client.get("/company/ТК1/settings").text
        carrier = set(client.get("/api/companies/ТК1/settings").json()) - META
        forwarder = set(client.get("/api/companies/Эксп1/settings").json()) - META
        assert _keys(page) == carrier
        carrier_only = set(re.findall(r'data-key="([^"]+)"[^>]*data-carrier', page))
        assert (
            carrier_only
            == carrier - forwarder
            == {
                "cost_rub_per_km",
                "empty_cost_rub_per_km",
                "second_leg_profit_lift_pct",
                "rate_refresh_hours",
                "fleet_size",
                "home_direction_margin",
                "idle_margin_discount",
                "chain_surcharge",
                "round_trip_margin_pct",
                "route_day_min",
                "route_day_wait_hours",
                "route_day_tie_rub",
                "rival_edge_rub",
                "reply_reserve_min",
                "return_ask_limit",
                "search_empty_km",
                "deal_pace_days",
                "concession_step",
                # Остальные «Параметры ТК» схемы: на странице компании те же числа.
                "out_direction_margin",
                "pass_direction_margin",
                "idle_step_hours",
                "idle_discount_cap",
                "chain_surcharge_cap",
                "margin_min",
                "margin_max",
                "position_value_share_pct",
                "wait_day_cost",
                "position_expected_rate",
                "hold_for_own_cargo",
            }
        )
        assert page.index("/static/settings-kit.js") < page.index("/static/company-settings.js")
        # Разделы одной стороны сделки помечены: у другой роли их скрывают в JS.
        assert 'id="sec-fleet" data-for="carrier"' in page
        assert 'id="sec-answer" data-for="carrier"' in page
        assert 'id="sec-margin" data-for="forwarder"' in page
        assert 'id="sec-poll" data-for="forwarder"' in page
        script = client.get("/static/company-settings.js").text
        assert "card.hidden = card.dataset.for !== kind" in script
        assert "setInactive" not in script
        kit = client.get("/static/settings-kit.js").text
        assert "!card.hidden" in kit


def test_company_payload_lists_colors_for_navigation(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        companies = client.get("/api/companies/ТК1/settings").json()["companies"]
        assert {"id", "name", "kind", "color"} <= set(companies[0])
        assert all(company["color"].startswith("#") for company in companies)


def test_system_defaults_stay_at_scenario_after_save(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        before = client.get("/api/settings/defaults").json()
        assert before == client.get("/api/settings").json()
        body = client.get("/api/settings").json()
        body["movement"]["speed_kmh"] = 480
        body["day"]["start"] = "09:00"
        assert client.post("/api/settings", json=body).status_code == 200
        assert client.get("/api/settings").json()["movement"]["speed_kmh"] == 480
        after = client.get("/api/settings/defaults").json()
        assert after == before
        assert after["movement"]["speed_kmh"] == 70
        assert after["day"]["start"] == "08:00"


def test_company_defaults_stay_at_scenario_after_save(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        defaults = client.get("/api/companies/ТК2/settings/defaults").json()
        body = {
            key: value for key, value in client.get("/api/companies/ТК2/settings").json().items() if key not in META
        }
        assert defaults == body
        body["cost_rub_per_km"] = 90
        body["margin_pct"] = 18
        assert client.post("/api/companies/ТК2/settings", json=body).status_code == 200
        assert client.get("/api/companies/ТК2/settings/defaults").json() == defaults
        assert defaults["cost_rub_per_km"] == 77
        assert defaults["empty_cost_rub_per_km"] == 61.6
        forwarder = client.get("/api/companies/Эксп1/settings/defaults").json()
        assert "cost_rub_per_km" not in forwarder
        assert "empty_cost_rub_per_km" not in forwarder
        assert "fleet_size" not in forwarder
        assert client.get("/api/companies/нет-такой/settings/defaults").status_code == 404


def test_defaults_survive_restart_with_overlay_files(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        body = client.get("/api/settings").json()
        body["cargo"]["expire_days"] = 5
        assert client.post("/api/settings", json=body).status_code == 200
        company = {
            key: value for key, value in client.get("/api/companies/ТК1/settings").json().items() if key not in META
        }
        company["fleet_size"] = 6
        assert client.post("/api/companies/ТК1/settings", json=company).status_code == 200
    # Новый процесс: свежая база, те же файлы оверлеев.
    with TestClient(_app(tmp_path, "again.sqlite")) as client:
        assert client.get("/api/settings").json()["cargo"]["expire_days"] == 5
        assert client.get("/api/settings/defaults").json()["cargo"]["expire_days"] == 7
        assert client.get("/api/companies/ТК1/settings").json()["fleet_size"] == 6
        assert client.get("/api/companies/ТК1/settings/defaults").json()["fleet_size"] == 5
        assert client.post("/api/sim/reset").status_code == 200
        assert client.get("/api/settings/defaults").json()["cargo"]["expire_days"] == 7


# Пункты шапки главной: подпись, ссылка. Текущий раздел — aria-current="page".
_HOME_NAV = [
    ("Маржа", "/margin"),
    ("Алгоритм ТК", "/algorithm"),
    ("Алгоритм Эксп", "/algorithm/forwarder"),
    ("Модель", "/model"),
    ("Настройки", "/settings"),
    ("Компании", "/settings/companies"),
    ("Прогоны", "/runs"),
]


def _top_nav(html: str) -> list[tuple[str, str, bool]]:
    header = re.search(r'<header class="top">(.*?)</header>', html, re.S)
    assert header is not None
    found = re.findall(r'<a class="nav-link"([^>]*)>([^<]*)</a>', header.group(1))
    links: list[tuple[str, str, bool]] = []
    for attrs, label in found:
        href = re.search(r'href="([^"]*)"', attrs)
        assert href is not None
        links.append((label, href.group(1), 'aria-current="page"' in attrs))
    return links


def test_site_header_matches_home(tmp_path: Path) -> None:
    """Шапка сайта на всех страницах — те же пункты, что на главной."""
    with TestClient(_app(tmp_path)) as client:
        home = _top_nav(client.get("/").text)
        assert [(label, href) for label, href, _current in home] == _HOME_NAV
        assert not any(current for _label, _href, current in home)

        pages = {
            "/company/ТК1": None,
            "/company/Эксп1": None,
            "/margin": "/margin",
            "/model": "/model",
            "/settings": "/settings",
            "/settings/companies": "/settings/companies",
            "/company/ТК1/settings": "/settings/companies",
            "/company/Эксп1/settings": "/settings/companies",
            "/company/ТК1/algorithm": "/algorithm",
            "/runs": "/runs",
        }
        for path, current_href in pages.items():
            links = _top_nav(client.get(path).text)
            assert [(label, href) for label, href, _current in links] == _HOME_NAV, path
            marked = [href for _label, href, current in links if current]
            assert marked == ([current_href] if current_href else []), path

        script = client.get("/static/company.js").text
        assert "#company-settings" not in script
        assert "Параметры" not in client.get("/company/ТК1").text.split("<header", 1)[1].split("</header>", 1)[0]
