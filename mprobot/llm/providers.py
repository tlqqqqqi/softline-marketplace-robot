"""OpenRouter chat-completions transport with JSON-schema output, reasoning effort and usage cost."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime

import httpx

from mprobot.llm.errors import LlmBadOutputError, LlmPermanentError, LlmRefusalError, LlmTemporaryError

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_HOSTS = frozenset({"openrouter.ai"})
ANYMODEL_URL = "https://anymodel.org/v1/chat/completions"
ANYMODEL_HOSTS = frozenset({"anymodel.org"})
_MAX_ERROR_CODE_CHARS = 72


@dataclass(frozen=True)
class ProviderResult:
    raw_json: str
    resolved_model: str
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: Decimal | None


def _retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    raw = value.strip()
    try:
        seconds = float(raw)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _cost(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


class OpenRouterProvider:
    name = "openrouter"

    def __init__(self, client: httpx.AsyncClient, *, api_key: str, url: str = OPENROUTER_URL) -> None:
        self._client = client
        self._api_key = api_key
        self._url = url

    def __repr__(self) -> str:  # never the key
        return f"OpenRouterProvider(url={self._url!r})"

    def _error_code(self, response: httpx.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            return "unknown"
        code: object = None
        if isinstance(payload, dict):
            error = payload.get("error")
            code = error.get("code") if isinstance(error, dict) else payload.get("code")
        text = str(code if code is not None else "unknown").strip() or "unknown"
        if self._api_key:
            text = text.replace(self._api_key, "[redacted]")
        return text[:_MAX_ERROR_CODE_CHARS]

    def request_body(
        self, *, model: str, messages: list[dict], schema: dict, schema_name: str,
        effort: str | None, max_tokens: int | None,
    ) -> dict:
        body: dict = {
            "model": model,
            "messages": messages,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
            "usage": {"include": True},
            # only route to endpoints that honour response_format / reasoning
            "provider": {"require_parameters": True},
        }
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if effort is not None:
            body["reasoning"] = {"effort": effort}
        return body

    async def complete(
        self, *, model: str, messages: list[dict], schema: dict, schema_name: str, timeout: float,
        effort: str | None = None, max_tokens: int | None = None,
    ) -> ProviderResult:
        try:
            response = await self._client.post(
                self._url,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json=self.request_body(model=model, messages=messages, schema=schema, schema_name=schema_name,
                                       effort=effort, max_tokens=max_tokens),
                timeout=timeout,
            )
        except (httpx.UnsupportedProtocol, httpx.LocalProtocolError):
            raise
        except httpx.TransportError as exc:
            raise LlmTemporaryError(f"transport error ({type(exc).__name__})", provider=self.name) from exc
        status = response.status_code
        if status != 200:
            detail = f"HTTP {status} (code={self._error_code(response)})"
            if status == 429:
                raise LlmTemporaryError(detail, provider=self.name,
                                        retry_after=_retry_after_seconds(response.headers.get("Retry-After")))
            if status >= 500 or status == 408:
                raise LlmTemporaryError(detail, provider=self.name)
            raise LlmPermanentError(detail, provider=self.name)
        return self._parse(response)

    def _parse(self, response: httpx.Response) -> ProviderResult:
        usage: dict = {}
        resolved: object = None

        def bad(code: str, cls: type[LlmBadOutputError] = LlmBadOutputError) -> LlmBadOutputError:
            return cls(f"HTTP 200 (code={code})", provider=self.name,
                       resolved_model=resolved if isinstance(resolved, str) and resolved else None,
                       tokens_in=_int_or_none(usage.get("prompt_tokens")),
                       tokens_out=_int_or_none(usage.get("completion_tokens")), cost_usd=_cost(usage.get("cost")))

        try:
            payload = response.json()
        except ValueError as exc:
            raise bad("invalid_json") from exc
        if not isinstance(payload, dict):
            raise bad("invalid_payload")
        if isinstance(payload.get("error"), dict):  # OpenRouter can report upstream errors with 200
            raise LlmTemporaryError(f"HTTP 200 (code={payload['error'].get('code')})", provider=self.name)
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        resolved = payload.get("model")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise bad("missing_choices")
        choice = choices[0]
        message = choice.get("message")
        finish = choice.get("finish_reason")
        if not isinstance(message, dict):
            raise bad("missing_message")
        if message.get("refusal") or finish == "content_filter":
            raise bad("model_refusal", LlmRefusalError)
        if finish == "length":
            raise bad("truncated")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise bad("missing_content")
        return ProviderResult(
            raw_json=content,
            resolved_model=resolved if isinstance(resolved, str) and resolved else "",
            tokens_in=_int_or_none(usage.get("prompt_tokens")),
            tokens_out=_int_or_none(usage.get("completion_tokens")),
            cost_usd=_cost(usage.get("cost")),
        )


class AnyModelProvider(OpenRouterProvider):
    """AnyModel's OpenAI-compatible gateway: the same transport and error handling, a plain OpenAI request body
    (no OpenRouter `usage` / `provider` routing fields, no reasoning parameter - GLM routes reject it there).
    AnyModel bills in its own balance tokens, so `cost_usd` stays None."""

    name = "anymodel"

    def __init__(self, client: httpx.AsyncClient, *, api_key: str, url: str = ANYMODEL_URL) -> None:
        super().__init__(client, api_key=api_key, url=url)

    def __repr__(self) -> str:  # never the key
        return f"AnyModelProvider(url={self._url!r})"

    def request_body(
        self, *, model: str, messages: list[dict], schema: dict, schema_name: str,
        effort: str | None, max_tokens: int | None,
    ) -> dict:
        body = super().request_body(model=model, messages=messages, schema=schema, schema_name=schema_name,
                                    effort=None, max_tokens=max_tokens)
        body.pop("usage", None)
        body.pop("provider", None)
        return body
