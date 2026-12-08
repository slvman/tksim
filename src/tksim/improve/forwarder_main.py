"""Команда ``tksim-improve-forwarder``: цикл месячных прогонов и правок схемы Эксп1.

Каталог цикла — ``improve-forwarder/``. Команда ``tksim-improve`` и её каталог ``improve/`` не трогает.
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

from tksim.improve.client import DEFAULT_MODEL, DEFAULT_TIMEOUT_S, OpenAIClient
from tksim.improve.forwarder_loop import default_loop_root, run_loop
from tksim.improve.loop import ImproveClient, ImproveError, Runner
from tksim.resources import runtime_dir
from tksim.web.settings import SettingsError


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(argv))


def run(
    argv: list[str] | None = None,
    *,
    runner: Runner | None = None,
    client: ImproveClient | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Цикл улучшения настроек Эксп1: месяц симуляции, разбор OpenAI, следующий прогон",
    )
    parser.add_argument("--seed", type=int, default=4)
    parser.add_argument("--months", type=int, default=1)
    parser.add_argument(
        "--patience",
        type=int,
        default=3,
        help="стоп после стольких прогонов подряд без роста признанной прибыли Эксп1",
    )
    parser.add_argument("--max-runs", type=int, default=0, help="предел прогонов; 0 — только условие остановки")
    parser.add_argument("--home", type=Path, default=None, help="каталог циклов, по умолчанию improve-forwarder/")
    parser.add_argument(
        "--settings",
        type=Path,
        default=None,
        help="откуда скопировать стартовые настройки; файлы источника не меняются",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    args = parser.parse_args(argv)
    if args.months < 1:
        print("месяц: нужно число больше 0", file=sys.stderr)
        return 1
    if args.patience < 1:
        print("patience: нужно число больше 0", file=sys.stderr)
        return 1
    if args.max_runs < 0:
        print("max-runs: нужно число не меньше 0", file=sys.stderr)
        return 1
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print("timeout: нужно конечное число больше 0", file=sys.stderr)
        return 1
    home = default_loop_root() if args.home is None else args.home
    settings = runtime_dir() if args.settings is None else args.settings
    caller = client
    if caller is None:
        caller = OpenAIClient(model=args.model, timeout_s=args.timeout)
    try:
        result = run_loop(
            home,
            settings,
            seed=args.seed,
            months=args.months,
            patience=args.patience,
            max_runs=None if args.max_runs == 0 else args.max_runs,
            runner=runner,
            client=caller,
            emit=lambda line: print(line, flush=True),
        )
    except (ImproveError, SettingsError, RuntimeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(result.summary_line(), flush=True)
    return 0 if result.status != "model" else 2


if __name__ == "__main__":
    main()
