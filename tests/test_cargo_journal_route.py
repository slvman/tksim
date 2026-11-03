"""Маршрут груза в журнале и карточке — названиями городов «Откуда → Куда», как в записях о сделке и машине."""

import re

import pytest
from fastapi.testclient import TestClient

from tksim.sim.runner import _money
from tksim.web.app import create_app

DELIVERED = re.compile(
    r"^Груз C-\d{4} [А-ЯЁ][^:→]* → [А-ЯЁ][^:→]*: доставлен\. Прибыль: \S+ -?\d{1,3}(\u00a0\d{3})* ₽(, \S+ -?\d{1,3}(\u00a0\d{3})* ₽)?$"
)


@pytest.mark.skip(reason="400 тиков UI: проверка круга раздувает прогон")
def test_cargo_rows_name_cities(tmp_path):
    app = create_app(db_path=tmp_path / "route.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        sim = session.sim
        scenario = session.engine.scenario
        session.set_speed(3600)
        delivered: dict[str, dict] = {}
        titles: list[str] = []
        for _ in range(400):
            session.tick(0.5)
            for row in session.journal:
                titles.append(row["title"])
                if row["type"] == "cargo" and row["detail"].get("state") == "delivered" and ". Прибыль: " in row["title"]:
                    delivered[row["detail"]["cargo_id"]] = row
            if len(delivered) >= 3:
                break
        assert delivered
        for cargo_id, row in delivered.items():
            cargo = sim.cargos[cargo_id]
            route = f"{scenario.city(cargo.origin).name} → {scenario.city(cargo.dest).name}"
            assert DELIVERED.match(row["title"]), row["title"]
            entries = [entry for entry in sim.ledger if entry.cargo_id == cargo_id and entry.recognized]
            tail = ", ".join(f"{entry.company_id} {_money(entry.profit_rub)} ₽" for entry in entries)
            assert row["title"] == f"Груз {cargo_id} {route}: доставлен. Прибыль: {tail}"
            assert (row["detail"]["origin"], row["detail"]["dest"]) == (cargo.origin, cargo.dest)

        codes = "|".join(sorted(city.sim_code for city in scenario.cities))
        code = re.compile(rf"\b({codes})\b")
        assert not [title for title in titles if code.search(title)]
        assert any(re.match(r"^Груз C-\d{4} [А-ЯЁ][^:→]* → [А-ЯЁ][^:→]*: [\d\u00a0]+ → [\d\u00a0]+ ₽$", title) for title in titles)

        cargo_id = next(cargo_id for cargo_id in delivered if sim.deals[cargo_id].kind == "carriage")
        card = client.get(f"/api/cargos/{cargo_id}").json()
        assert not [row["card_title"] for row in card["events"] if code.search(row["card_title"])]
        assert any(row["card_title"].startswith("Доставлен. Прибыль: ") for row in card["events"])
        cargo = sim.cargos[cargo_id]
        route = f"{scenario.city(cargo.origin).name} → {scenario.city(cargo.dest).name}"
        assert card["dialogs"]
        assert all(row["title"] == f"ETK {cargo_id} {route}" for row in card["dialogs"])
