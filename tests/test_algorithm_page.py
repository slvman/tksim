"""Страница алгоритма ТК: свой вариант, вариант по умолчанию, живой прогон и файл рядом со сценарием."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tksim.algorithm import DEFAULT_ALGORITHM, VERSION, default_document
from tksim.scenario import with_company_tuning
from tksim.web.app import create_app
from tksim.web.settings import SettingsError


def _app(tmp_path: Path, db: str = "web.sqlite"):
    return create_app(
        db_path=tmp_path / db,
        seed=4,
        autostart=False,
        settings_path=tmp_path / "system.json",
        company_settings_path=tmp_path / "companies.json",
        algorithm_path=tmp_path / "algorithms.json",
    )


def _company(app, company_id: str):
    return app.state.session.engine.scenario.find_company(company_id)


def _instant(document: dict[str, Any]) -> dict[str, Any]:
    return next(node for node in document["nodes"] if node["id"] == "instant")


def test_page_opens_for_carriers(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        first = client.get("/algorithm", follow_redirects=False)
        assert first.status_code == 307
        assert first.headers["location"] == "/company/%D0%A2%D0%9A1/algorithm"
        page = client.get("/company/ТК1/algorithm")
        assert page.status_code == 200
        assert "Алгоритм ТК" in page.text and "/static/algorithm.js" in page.text
        # У экспедитора своя схема на той же странице: tests/test_forwarder_algorithm.py.
        assert client.get("/company/Эксп1/algorithm").status_code == 200
        assert client.get("/company/нет-такой/algorithm").status_code == 404
        assert client.get("/api/companies/Эксп1/algorithm").json()["side"] == "forwarder"
        assert client.get("/api/companies/нет-такой/algorithm").status_code == 404
        for name in ("algorithm.js", "algorithm.css"):
            assert client.get(f"/static/{name}").status_code == 200
        # Ссылка на редактор есть в шапке остальных страниц.
        for path in ("/", "/margin", "/settings", "/settings/companies", "/company/ТК1"):
            assert 'href="/algorithm"' in client.get(path).text, path


def test_carrier_starts_on_the_builtin_scheme(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        data = client.get("/api/companies/ТК2/algorithm").json()
        assert data["id"] == "ТК2" and data["own"] is False and data["default_saved"] is False
        assert data["algorithm"] == data["default"] == data["builtin"] == DEFAULT_ALGORITHM.to_dict()
        assert [item["id"] for item in data["carriers"]] == ["ТК1", "ТК2", "ТК3"]
        assert data["policy"] == {
            "carrier_offer_window_min": 0,
            "carrier_offer_window_max": 20,
            "carrier_stall_max_min": 40,
        }
        assert data["daily_agent"] is False and client.get("/api/companies/ТК1/algorithm").json()["daily_agent"] is True
        assert len(data["revision"]) == 16
        kinds = {item["key"] for item in data["catalog"]["blocks"]}
        assert {"start", "proposal", "wait", "ready", "confirm", "decline"} <= kinds
        assert not {"wait_window", "stall", "window_closed"} & kinds
        assert not (tmp_path / "algorithms.json").exists()
    assert _company(app, "ТК2").flow is DEFAULT_ALGORITHM


def test_own_variant_changes_one_carrier_and_survives_restart(tmp_path: Path) -> None:
    app = _app(tmp_path)
    document = default_document()
    _instant(document)["params"]["extra"] = 2
    document["params"]["out_direction_margin"] = 14
    document["params"]["concession_step"] = 1.5
    with TestClient(app) as client:
        saved = client.post("/api/companies/ТК2/algorithm", json=document)
        assert saved.status_code == 200
        body = saved.json()
        assert body["own"] is True
        assert _instant(body["algorithm"])["params"]["extra"] == 2
        assert [item["own"] for item in body["carriers"]] == [False, True, False]
        company = _company(app, "ТК2")
        instant = company.flow.node("instant")
        assert instant is not None and instant.param("extra") == 2
        assert company.flow.params.out_direction_margin == 14
        # Число из пяти параметров порога сразу уходит в прогон.
        assert company.tuning.concession_step == 1.5 and company.tuning.home_direction_margin == 4
        assert _company(app, "ТК1").flow is DEFAULT_ALGORITHM
        assert app.state.session.sim.generator.scenario is app.state.session.engine.scenario
    stored = json.loads((tmp_path / "algorithms.json").read_text(encoding="utf-8"))
    assert stored["default"] is None and list(stored["companies"]) == ["ТК2"]

    again = _app(tmp_path, "fresh.sqlite")
    with TestClient(again) as client:
        body = client.get("/api/companies/ТК2/algorithm").json()
        assert body["own"] is True and _instant(body["algorithm"])["params"]["extra"] == 2
        assert _company(again, "ТК2").tuning.concession_step == 1.5
        # Сброс прогона читает тот же файл.
        assert client.post("/api/sim/reset").status_code == 200
        assert _company(again, "ТК2").flow.params.out_direction_margin == 14
        assert _company(again, "ТК1").flow is DEFAULT_ALGORITHM


def test_broken_scheme_is_not_saved(tmp_path: Path) -> None:
    app = _app(tmp_path)
    document = default_document()
    document["edges"] = [edge for edge in document["edges"] if (edge["from"], edge["port"]) != ("instant", "no")]
    with TestClient(app) as client:
        refused = client.post("/api/companies/ТК1/algorithm", json=document)
        assert refused.status_code == 422
        assert "не подключён выход «нет»" in refused.json()["detail"]
        assert client.post("/api/companies/ТК1/algorithm", content="{").status_code == 422
        # Схема ТК экспедитору не подходит: у него свои блоки.
        assert client.post("/api/companies/Эксп1/algorithm", json=default_document()).status_code == 422
        assert client.post("/api/companies/нет-такой/algorithm", json=default_document()).status_code == 404
        assert client.post("/api/algorithm/default", json={"nodes": []}).status_code == 422
        assert client.get("/api/companies/ТК1/algorithm").json()["own"] is False
    assert not (tmp_path / "algorithms.json").exists()
    assert _company(app, "ТК1").flow is DEFAULT_ALGORITHM


def test_default_variant_reaches_every_carrier_without_its_own(tmp_path: Path) -> None:
    app = _app(tmp_path)
    own = default_document()
    _instant(own)["params"]["extra"] = 1
    shared = default_document()
    _instant(shared)["params"]["extra"] = 8
    shared["params"]["round_trip_margin_pct"] = 7
    with TestClient(app) as client:
        assert client.post("/api/companies/ТК1/algorithm", json=own).status_code == 200
        # ТК2 сохраняет вариант по умолчанию из своего редактора и сама идёт по нему.
        assert client.post("/api/companies/ТК2/algorithm", json=own).status_code == 200
        saved = client.post("/api/algorithm/default", params={"company": "ТК2"}, json=shared)
        assert saved.status_code == 200
        body = saved.json()
        assert body["id"] == "ТК2" and body["own"] is False and body["default_saved"] is True
        assert body["applied_to"] == ["ТК2", "ТК3"] and body["kept_own"] == ["ТК1"]
        for carrier_id, extra, threshold in (("ТК1", 1, 5), ("ТК2", 8, 7), ("ТК3", 8, 7)):
            company = _company(app, carrier_id)
            instant = company.flow.node("instant")
            assert instant is not None and instant.param("extra") == extra, carrier_id
            assert company.tuning.round_trip_margin_pct == threshold, carrier_id

        # «Применить вариант по умолчанию»: свой вариант ТК1 снимается.
        followed = client.delete("/api/companies/ТК1/algorithm")
        assert followed.status_code == 200 and followed.json()["own"] is False
        assert _instant(followed.json()["algorithm"])["params"]["extra"] == 8
        assert _company(app, "ТК1").tuning.round_trip_margin_pct == 7
        assert client.delete("/api/companies/нет-такой/algorithm").status_code == 404
    stored = json.loads((tmp_path / "algorithms.json").read_text(encoding="utf-8"))
    assert stored["companies"] == {} and _instant(stored["default"])["params"]["extra"] == 8

    again = _app(tmp_path, "fresh.sqlite")
    for carrier_id in ("ТК1", "ТК2", "ТК3"):
        assert _company(again, carrier_id).tuning.round_trip_margin_pct == 7
    again.state.session.close()


def test_scheme_and_run_hold_the_same_threshold_numbers(tmp_path: Path) -> None:
    """Пять чисел порога в прогоне всегда равны числам схемы: отдельной копии нет."""
    app = _app(tmp_path)
    session = app.state.session
    with TestClient(app) as client:
        document = default_document()
        document["params"].update(home_direction_margin=6.5, chain_surcharge=4)
        assert client.post("/api/companies/ТК1/algorithm", json=document).status_code == 200
        company = _company(app, "ТК1")
        assert company.tuning.as_dict() == company.flow.params.tuning()
        assert company.tuning.home_direction_margin == 6.5 and company.tuning.chain_surcharge == 4
        # Прямая правка пяти чисел в прогоне попадает и в схему.
        session._use_scenario(
            with_company_tuning(session.engine.scenario, "ТК1", replace(company.tuning, concession_step=2.0))
        )
        company = _company(app, "ТК1")
        assert company.flow.params.concession_step == 2.0 and company.flow.params.home_direction_margin == 6.5
        assert _company(app, "ТК2").tuning.as_dict() == _company(app, "ТК2").flow.params.tuning()


def test_stale_editor_does_not_overwrite_a_newer_scheme(tmp_path: Path) -> None:
    """Редактор шлёт отметку версии. Пока он был открыт, схему изменили — запись отклоняется."""
    app = _app(tmp_path)
    with TestClient(app) as client:
        opened = client.get("/api/companies/ТК1/algorithm").json()
        newer = default_document()
        _instant(newer)["params"]["extra"] = 9
        other_tab = client.post("/api/companies/ТК1/algorithm", params={"base": opened["revision"]}, json=newer)
        assert other_tab.status_code == 200
        assert other_tab.json()["revision"] != opened["revision"]

        mine = default_document()
        mine["params"]["margin_max"] = 25
        refused = client.post("/api/companies/ТК1/algorithm", params={"base": opened["revision"]}, json=mine)
        assert refused.status_code == 409
        assert "Схему успели изменить" in refused.json()["detail"]
        kept = _company(app, "ТК1").flow
        assert kept.params.margin_max == 30 and kept.node("instant").param("extra") == 9

        # С новой отметкой или без отметки запись идёт.
        fresh = client.get("/api/companies/ТК1/algorithm").json()["revision"]
        assert client.post("/api/companies/ТК1/algorithm", params={"base": fresh}, json=mine).status_code == 200
        assert client.post("/api/companies/ТК1/algorithm", json=newer).status_code == 200
        assert _company(app, "ТК1").flow.params.margin_max == 30


def test_corrupt_file_is_reported(tmp_path: Path) -> None:
    (tmp_path / "algorithms.json").write_text('{"companies": {"ТК1": {"nodes": []}}}', encoding="utf-8")
    with pytest.raises(SettingsError, match="Файл алгоритмов ТК повреждён"):
        _app(tmp_path)


def test_file_saved_before_the_price_request_entry_gets_its_chain(tmp_path: Path) -> None:
    old = default_document()
    gone = {node["id"] for node in old["nodes"] if node["id"].startswith(("ask", "own", "answer"))}
    old["nodes"] = [node for node in old["nodes"] if node["id"] not in gone]
    old["edges"] = [edge for edge in old["edges"] if edge["from"] not in gone]
    old["version"] = 1
    _instant(old)["params"]["extra"] = 2
    (tmp_path / "algorithms.json").write_text(json.dumps({"default": old, "companies": {}}), encoding="utf-8")
    app = _app(tmp_path)
    with TestClient(app) as client:
        data = client.get("/api/companies/ТК1/algorithm").json()
        kinds = [node["type"] for node in data["algorithm"]["nodes"]]
        assert kinds.count("price_request") == 1 and "quote" in kinds and "poll_round_leg" in kinds
        assert kinds.count("own_cargo") == 1 and kinds.count("leg_answer") == 1
        assert data["algorithm"]["version"] == VERSION and _instant(data["algorithm"])["params"]["extra"] == 2
        assert {"price_request", "poll_round_leg", "await_leg", "quote"} <= {
            item["key"] for item in data["catalog"]["blocks"]
        }
        assert data["catalog"]["stages"]["ask"] == "после запроса ставки"
    assert _company(app, "ТК1").flow.entry("price_request") is not None


def test_yes_and_no_exits_are_bright_green_and_red(tmp_path: Path) -> None:
    """«Да» на схеме — яркий зелёный, «нет» — яркий красный: подпись, линия и список выходов."""
    app = _app(tmp_path)
    with TestClient(app) as client:
        css = client.get("/static/algorithm.css").text
        script = client.get("/static/algorithm.js").text

    assert "--port-yes: #00e676;" in css
    assert "--port-no: #ff3b30;" in css
    for selector in (
        '.algo-port[data-port="yes"]',
        '.algo-port[data-port="no"]',
        '.algo-edge-group[data-port="yes"] .algo-edge',
        '.algo-edge-group[data-port="no"] .algo-edge',
        ".algo-links b.is-yes",
        ".algo-links b.is-no",
    ):
        assert selector in css, selector
    yes = css.index('.algo-port[data-port="yes"]')
    no = css.index('.algo-port[data-port="no"]')
    hover = css.index(".algo-port:hover")
    # Цвет ветки перекрывает «не подключён» / «диалог закрыт», а наведение — цвет ветки.
    assert css.index(".algo-port.is-free {") < yes < hover
    assert css.index(".algo-port.is-open {") < no < hover
    assert "color: var(--port-yes)" in css[yes:no]
    assert "color: var(--port-no)" in css[no:hover]
    assert "background: #123d28" in css[yes:no]
    assert "background: #3d1818" in css[no:hover]
    # Подпись выхода берёт ключ порта: CSS красит data-port, список в свойствах — is-yes / is-no.
    assert "dot.dataset.port = port.key" in script
    assert 'port.key === "yes" ? "is-yes" : port.key === "no" ? "is-no"' in script
