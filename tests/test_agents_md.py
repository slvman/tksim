"""AGENTS.md в корне называет инварианты, без которых агент ломает экономику или живой сайт."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "AGENTS.md"

# Короткие якоря. Правка формулировки вокруг них тест не роняет.
_MARKERS = (
    "solo_start_markup_pct",
    "solo_ceiling_markup_pct",
    "08:00",
    "18:00",
    "docs/rules.md",
    "scenario.toml",
    "[[lane]]",
    "tksim-server",
    "/Users/slv/tksim",
    "127.0.0.1:8000",
    "uv run pytest",
    "uv run ruff check",
    "timeout-minutes: 20",
    "480",
    "Вопросы и ответы",
    "обнови main",
)


def test_agents_md_exists_and_names_the_invariants() -> None:
    text = AGENTS.read_text(encoding="utf-8")
    assert AGENTS.name == "AGENTS.md"
    assert len(text) > 2000
    missing = [marker for marker in _MARKERS if marker not in text]
    assert not missing
