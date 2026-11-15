"""Поведение UI из прежних замечаний: графики, фокус, прокрутка, обновление схемы."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
def test_review_history_ui():
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        ["node", str(root / "tests/review_history_ui.js"), str(root / "src/tksim/web/static")],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
