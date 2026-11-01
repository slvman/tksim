"""Одна команда: LocalBus, демо-ставки, дашборд на 127.0.0.1:8000."""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

import uvicorn

from tksim.web.app import create_app


def dashboard_db(seed: int) -> Path:
    """Временная база этого запуска. Предыдущий файл с тем же зерном убирается.

    Идентификатор прогона зависит от зерна, поэтому второй `tksim` в тот же
    файл упирался в уже существующую строку. Новый процесс начинает с пустой базы.
    """
    path = Path(tempfile.gettempdir()) / f"tksim-{seed}.sqlite"
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальный дашборд tksim")
    parser.add_argument("--seed", type=int, default=4)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    app = create_app(db_path=dashboard_db(args.seed), seed=args.seed, autostart=True)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
