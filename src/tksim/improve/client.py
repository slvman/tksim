"""Вызов Grok между прогонами. Ключ только из окружения, в журнал не пишется."""

from __future__ import annotations

import http.client
import json
import os
import ssl
import urllib.error
import urllib.request
from typing import Any

import certifi

from tksim.agents.daily import DailyAgentError, _message_text, _retriable

API_URL = "https://api.x.ai/v1/chat/completions"
API_KEY_ENV = "XAI_API_KEY"
DEFAULT_MODEL = "grok-4.7"
DEFAULT_TEMPERATURE = 0.2
DEFAULT_TIMEOUT_S = 180.0
DEFAULT_MAX_TOKENS = 4000
DEFAULT_RETRIES = 1
SYSTEM_PROMPT = (
    "Отвечай только JSON по схеме. reasoning — по-русски. "
    "Не выдумывай ставки ATI и ₽/км: в ответе только числа схемы ТК1 и reasoning."
)
PROPOSAL_SYSTEM_PROMPT = (
    "Отвечай только JSON по переданной схеме. reasoning — по-русски. "
    "В ответе список предложений и reasoning, не числа схемы."
)


class GrokClient:
    """Chat Completions xAI. Модель по умолчанию — старшая Grok."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        temperature: float = DEFAULT_TEMPERATURE,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        retries: int = DEFAULT_RETRIES,
    ) -> None:
        self.model = model
        self.temperature = temperature
        self.timeout_s = timeout_s
        self.max_tokens = max_tokens
        self.retries = retries

    def complete(
        self,
        prompt: str,
        response_format: dict[str, Any] | None = None,
        system: str | None = None,
    ) -> str:
        key = os.environ.get(API_KEY_ENV, "").strip()
        if not key:
            raise DailyAgentError(f"нет ключа {API_KEY_ENV}")
        if not self.model.strip():
            raise DailyAgentError("не задано имя модели")
        if response_format is None:
            raise DailyAgentError("нет схемы ответа")
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT if system is None else system},
                {"role": "user", "content": prompt},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "response_format": response_format,
        }
        request = urllib.request.Request(
            API_URL,
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            method="POST",
        )
        attempts = 1 + max(0, self.retries)
        last: DailyAgentError | None = None
        context = ssl.create_default_context(cafile=certifi.where())
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout_s, context=context) as response:
                    payload = response.read()
                return _message_text(payload.decode("utf-8"))
            except (http.client.IncompleteRead, http.client.RemoteDisconnected) as exc:
                raise DailyAgentError("обрыв ответа") from exc
            except UnicodeDecodeError as exc:
                raise DailyAgentError("обрыв ответа") from exc
            except TimeoutError as exc:
                raise DailyAgentError("таймаут") from exc
            except urllib.error.HTTPError as exc:
                try:
                    exc.read()
                except Exception:
                    pass
                last = DailyAgentError(f"ошибка API ({exc.code})")
                if _retriable(exc.code) and attempt + 1 < attempts:
                    continue
                raise last from exc
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, TimeoutError):
                    raise DailyAgentError("таймаут") from exc
                reason = str(exc.reason)
                if "CERTIFICATE_VERIFY_FAILED" in reason:
                    raise DailyAgentError("ошибка SSL") from exc
                raise DailyAgentError("ошибка API") from exc
        if last is None:
            raise DailyAgentError("ошибка API")
        raise last
