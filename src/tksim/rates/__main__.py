"""Команда `tksim-rates`: один съём средних ставок ATI в data/."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tksim.rates.capture import AuthError, capture, urllib_transport, write_snapshot
from tksim.rates.snapshot import data_dir, repo_root
from tksim.rates.token import TokenError, load_token, redact
from tksim.scenario import load_scenario


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(argv))


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Снять средние ставки ATI (20 т, тент, без НДС) в файл снимка")
    parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="каталог снимка, по умолчанию data/ в корне репозитория",
    )
    args = parser.parse_args(argv)
    root = repo_root()
    try:
        token = load_token(root)
    except TokenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    directory = args.dir or data_dir(root)
    scenario = load_scenario()
    try:
        document, report = capture(scenario, transport=urllib_transport(token), secret=token)
    except AuthError as exc:
        print(redact(str(exc), token), file=sys.stderr)
        return 1
    print(redact(report, token))
    if not document["lanes"]:
        print("Файл не записан: ни одного направления со средней ставкой.", file=sys.stderr)
        return 1
    path = write_snapshot(directory, document)
    print(f"Файл: {path}")
    return 0


if __name__ == "__main__":
    main()
