"""Ресурсы поставки отделены от каталога пользовательских настроек и снимков."""

from __future__ import annotations

import os
from pathlib import Path


def _source_root() -> Path | None:
    root = Path(__file__).resolve().parents[2]
    if (root / "pyproject.toml").is_file() and (root / "src" / "tksim").is_dir():
        return root
    return None


def resource_path(name: str) -> Path:
    root = _source_root()
    if root is not None:
        if name == "average_prices_demo.json":
            return root / "tests" / "fixtures" / name
        return root / name
    return Path(__file__).resolve().parent / "_data" / name


def runtime_dir() -> Path:
    override = os.environ.get("TKSIM_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return _source_root() or Path.home() / ".tksim"
