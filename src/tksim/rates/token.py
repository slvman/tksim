"""Токен ATI только из окружения или secrets.toml. В argv и в файлы снимка не попадает."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

TOKEN_ENV = "ATI_TOKEN"
SECRETS_NAME = "secrets.toml"


class TokenError(RuntimeError):
    pass


def load_token(root: Path) -> str:
    env = os.environ.get(TOKEN_ENV, "").strip()
    if env:
        return env
    path = root / SECRETS_NAME
    if path.is_file():
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        value = raw.get("ati_token")
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise TokenError(
        "Токен ATI не найден. Положите ati_token в secrets.toml в корне репозитория "
        "или задайте переменную ATI_TOKEN. В аргументы команды токен передавать нельзя."
    )


def redact(text: str, secret: str) -> str:
    if not secret or not text:
        return text
    cleaned = text.replace(secret, "…")
    bearer = f"Bearer {secret}"
    if bearer in cleaned:
        cleaned = cleaned.replace(bearer, "Bearer …")
    return cleaned
