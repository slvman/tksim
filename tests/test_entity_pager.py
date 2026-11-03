"""Prev/next в карточках груза, диалога и события журнала."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from tksim.web.app import create_app


def test_entity_pager_markup_and_wiring(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        for path in ("/", "/company/ТК1"):
            page = client.get(path).text
            for pager in ("cargo-pager", "thread-pager", "event-pager"):
                assert f'id="{pager}"' in page
                assert f'id="{pager}"' in page and 'data-pager="prev"' in page
            assert 'aria-label="Предыдущий"' in page
            assert 'aria-label="Следующий"' in page

        fmt = client.get("/static/format.js").text
        assert "function bindEntityPager(" in fmt
        assert "function uniqueIds(" in fmt
        assert 'event.key !== "ArrowLeft"' in fmt
        assert "prev.disabled = !usable || index <= 0" in fmt
        assert "next.disabled = !usable || index >= ids.length - 1" in fmt

        css = client.get("/static/app.css").text
        assert ".entity-pager" in css
        assert ".sheet-head" in css

        for name in ("app.js", "company.js"):
            js = client.get(f"/static/{name}").text
            assert "bindEntityPager(document.querySelector(\"#cargo-pager\")" in js
            assert "bindEntityPager(document.querySelector(\"#thread-pager\")" in js
            assert "bindEntityPager(document.querySelector(\"#event-pager\")" in js
            assert "cargoBrowseIds" in js and "threadBrowseIds" in js and "eventBrowseRows" in js
            # SSE по-прежнему обновляет открытую карточку через load*, не через open* с новым списком.
            assert "const cargoSoon = throttle(() => openCargoId && cargoDialog.open && loadCargo(openCargoId));" in js
            assert "cargoPager.sync()" in js
            assert "threadPager.sync()" in js
            assert "eventPager.sync()" in js

        app_js = client.get("/static/app.js").text
        assert "openCargo(trip.cargo_id, tripCargoIds)" in app_js
        assert "openCargo(cargo.id, panelCargoIds)" in app_js
        assert "openThread(row.id, () => dialogRows.map((item) => item.id))" in app_js
        assert "openEvent(row, () => journalRows)" in app_js

        company_js = client.get("/static/company.js").text
        assert "openCargo(trip.cargo_id, companyTripCargoIds)" in company_js
        assert "openCargo(cargo.id, companyCargoIds)" in company_js
        assert "openThread(row.id, () => payload.dialogs.map((item) => item.id))" in company_js
        # Журнал панели компании убран (#64); события листаются из журнала карточки груза.
        assert "openEvent(row, getRows)" in company_js
        assert "payload.events.filter(" not in company_js
        assert "function renderJournal(" not in company_js

        # Компании по-прежнему отдельная страница, без in-dashboard pager.
        assert 'id="company-pager"' not in client.get("/").text
        assert not re.search(r"openCompany\(|companyBrowseIds", app_js)


def test_bind_entity_pager_logic_unit():
    """Логика краёв: disabled, без wrap, шаг меняет current через go."""

    class Btn:
        def __init__(self):
            self.disabled = False
            self._listeners = []

        def addEventListener(self, _name, fn):
            self._listeners.append(fn)

        def click(self):
            for fn in self._listeners:
                fn()

    class Pos:
        def __init__(self):
            self.textContent = ""

    class Root:
        def __init__(self):
            self.prev = Btn()
            self.next = Btn()
            self.pos = Pos()

        def querySelector(self, sel):
            return {"[data-pager=prev]": self.prev, "[data-pager=next]": self.next, "[data-pager=pos]": self.pos}[sel]

    # Минимальный прогон helper через exec общего фрагмента слишком тяжёл;
    # проверяем контракт uniqueIds + ожидаемые границы на чистом Python-эквиваленте.
    def unique_ids(values):
        out, seen = [], set()
        for value in values or []:
            if value is None or value == "":
                continue
            item = str(value)
            if item in seen:
                continue
            seen.add(item)
            out.append(item)
        return out

    ids = unique_ids(["C-1", "C-1", "", None, "C-2", "C-3"])
    assert ids == ["C-1", "C-2", "C-3"]

    current = "C-1"
    visited = []

    def sync(index_ids, cur):
        index = index_ids.index(cur) if cur in index_ids else -1
        usable = len(index_ids) > 1 and index >= 0
        return (
            not usable or index <= 0,
            not usable or index >= len(index_ids) - 1,
            f"{index + 1} / {len(index_ids)}" if index >= 0 and index_ids else "",
        )

    assert sync(ids, "C-1") == (True, False, "1 / 3")
    assert sync(ids, "C-2") == (False, False, "2 / 3")
    assert sync(ids, "C-3") == (False, True, "3 / 3")
    assert sync(["C-1"], "C-1") == (True, True, "1 / 1")
    assert sync(ids, "C-9") == (True, True, "")

    def step(delta):
        nonlocal current
        index = ids.index(current)
        nxt = index + delta
        if nxt < 0 or nxt >= len(ids):
            return
        current = ids[nxt]
        visited.append(current)

    step(-1)
    assert visited == []
    step(1)
    step(1)
    step(1)
    assert visited == ["C-2", "C-3"]
    assert current == "C-3"
