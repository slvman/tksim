"""У каждого поп-апа один крестик в том же виде, что у диалога. Диалог не дублирует кнопку."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from tksim.web.app import create_app

CLOSE_X = re.compile(
    r'<button\b(?=[^>]*\baria-label="Закрыть")(?=[^>]*\btype="button")[^>]*>×</button>'
)
DIALOG = re.compile(r"<dialog\b[^>]*>.*?</dialog>", re.DOTALL)


def _xs(html: str) -> list[str]:
    return CLOSE_X.findall(html)


def test_every_popup_has_one_dialog_close_button(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        home = client.get("/").text
        company = client.get("/company/ТК1").text
        algorithm = client.get("/company/ТК1/algorithm", follow_redirects=True).text
        others = [
            client.get(path).text
            for path in ("/settings", "/settings/companies", "/company/ТК1/settings", "/margin", "/model")
        ]

    # Диалог уже закрывается своим крестиком — второй не добавляем.
    for page in (home, company):
        thread = next(block for block in DIALOG.findall(page) if 'id="thread-dialog"' in block)
        assert thread.count('id="thread-close"') == 1
        assert "dialog-x" not in thread
        assert len(_xs(thread)) == 1

    expected = {
        "event-dialog": "event-x",
        "cargo-dialog": "cargo-x",
        "miss-dialog": "miss-x",
        "reset-dialog": "reset-x",
    }
    home_dialogs = {re.search(r'id="([^"]+)"', block).group(1): block for block in DIALOG.findall(home)}
    assert set(home_dialogs) == set(expected) | {"thread-dialog"}
    for dialog_id, button_id in expected.items():
        block = home_dialogs[dialog_id]
        assert len(_xs(block)) == 1
        assert f'id="{button_id}"' in block
        assert 'class="dialog-x"' in block

    company_dialogs = {re.search(r'id="([^"]+)"', block).group(1): block for block in DIALOG.findall(company)}
    assert set(company_dialogs) == (set(expected) - {"reset-dialog"}) | {"thread-dialog"}
    for dialog_id in company_dialogs:
        if dialog_id == "thread-dialog":
            continue
        block = company_dialogs[dialog_id]
        assert len(_xs(block)) == 1
        assert f'id="{expected[dialog_id]}"' in block

    # Подтверждение на странице алгоритма — поп-ап без своего крестика. Панель параметров уже с крестиком.
    assert algorithm.count('id="algo-confirm-x"') == 1
    assert algorithm.count('id="algo-params-close"') == 1
    assert len(_xs(algorithm)) == 1
    assert 'class="dialog-x" id="algo-confirm-x"' in algorithm

    for page in others:
        assert not DIALOG.search(page)
        assert "dialog-x" not in page
        assert not _xs(page)


def test_popup_close_uses_the_same_window(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        app_js = client.get("/static/app.js").text
        company_js = client.get("/static/company.js").text
        algorithm_js = client.get("/static/algorithm.js").text
        css = client.get("/static/app.css").text

    for js in (app_js, company_js):
        assert "function closeEventDialog()" in js
        assert 'document.querySelector("#event-close").addEventListener("click", closeEventDialog)' in js
        assert 'document.querySelector("#event-x").addEventListener("click", closeEventDialog)' in js
        assert 'document.querySelector("#cargo-x").addEventListener("click", () => cargoDialog.close())' in js
        assert 'document.querySelector("#miss-x").addEventListener("click", () => missDialog.close())' in js
        # Прежние кнопки и Escape/фон не переписываем: слушатели диалога на месте.
        assert 'document.querySelector("#thread-close").addEventListener("click", () => threadDialog.close())' in js
        assert 'document.querySelector("#cargo-close").addEventListener("click", () => cargoDialog.close())' in js
        assert 'document.querySelector("#miss-close").addEventListener("click", () => missDialog.close())' in js

    assert 'document.querySelector("#reset-x").addEventListener("click", () => resetDialog.close())' in app_js
    assert "reset-x" not in company_js
    assert '$("#algo-confirm-x").addEventListener("click", closeConfirm)' in algorithm_js
    assert '$("#algo-confirm-no").addEventListener("click", closeConfirm)' in algorithm_js
    assert 'if (state.confirm) closeConfirm();' in algorithm_js

    assert "button.dialog-x" in css
    assert "padding: 3px 9px" in css
    assert "font-size: 12px" in css
    assert "dialog > button.dialog-x" in css
    assert "top: 10px" in css
    assert "right: 12px" in css
