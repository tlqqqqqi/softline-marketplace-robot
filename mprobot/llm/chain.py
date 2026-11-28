"""Model chain: primary model, then one fallback, each with bounded retries; every attempt logged.

Policy per attempt:
- temporary error (transport, 429, 5xx): retry the same model up to `attempts_per_model`, honouring
  Retry-After (capped), then move to the next model;
- bad output (not JSON, schema mismatch in `parse`, refusal, truncation) or permanent error (4xx):
  move to the next model at once;
- no model left: ChainDead (the caller leaves the lot for manager review). `ChainDead.retryable` is True
  when the last model ran out of retries on temporary errors (worth a later retry), False when it gave
  bad output or a permanent error (a retry would replay the same failure).

Usage from a stage:

    chain = make_chain(settings, DbCallLog(session_factory), role="small")
    verdict, meta = await chain.run(stage="classify", task="classify", lot_id=lot.id,
                                    messages=msgs, schema=SCHEMA, schema_name="classify_v1",
                                    parse=Verdict.model_validate)

`parse` receives the decoded JSON and returns the typed result; raising pydantic.ValidationError,
ValueError, KeyError or TypeError counts as bad output. `models=[...]` overrides the chain (e.g.
pick_sku escalating to the fallback model when confidence < 0.8); `is_fallback=True` logs such a run as a
fallback call.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, TypeVar

import httpx
from pydantic import ValidationError

from mprobot.config import Settings
from mprobot.llm.calllog import CallLog, LlmCallRecord
from mprobot.llm.errors import LlmBadOutputError, LlmError, LlmPermanentError, LlmTemporaryError
from mprobot.llm.providers import ANYMODEL_HOSTS, OPENROUTER_HOSTS, AnyModelProvider, OpenRouterProvider
from mprobot.sources.http import make_llm_client, normalize_egress_proxy_url

T = TypeVar("T")
_RETRY_AFTER_CAP_SECONDS = 20.0


@dataclass(frozen=True)
class ModelSpec:
    model: str
    effort: str | None = None


@dataclass(frozen=True)
class CallMeta:
    model: str
    resolved_model: str
    effort: str | None
    is_fallback: bool
    attempts: int  # total attempts across models for this run
    latency_ms: int
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: Decimal | None
    call_id: int | None  # llm_calls.id of the successful attempt


class ChainDead(LlmError):
    """Every model in the chain failed for this call."""

    def __init__(self, detail: str, *, attempts: int, retryable: bool = False) -> None:
        super().__init__(detail)
        self.attempts = attempts
        self.retryable = retryable


class LlmChain:
    def __init__(
        self,
        provider: OpenRouterProvider,
        *,
        primary: ModelSpec,
        fallback: ModelSpec | None,
        call_log: CallLog,
        fallback_provider: OpenRouterProvider | None = None,
        attempts_per_model: int = 2,
        timeout: float = 90.0,
        max_tokens: int | None = 4000,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if attempts_per_model < 1:
            raise ValueError("attempts_per_model must be >= 1")
        self.provider = provider
        self.fallback_provider = fallback_provider or provider
        self.primary = primary
        self.fallback = fallback
        self.call_log = call_log
        self.attempts_per_model = attempts_per_model
        self.timeout = timeout
        self.max_tokens = max_tokens
        self._sleep = sleep

    async def run(
        self,
        *,
        stage: str,
        task: str | None,
        lot_id: int | None,
        messages: list[dict],
        schema: dict,
        schema_name: str,
        parse: Callable[[object], T],
        models: Sequence[ModelSpec] | None = None,
        is_fallback: bool | None = None,
    ) -> tuple[T, CallMeta]:
        order = list(models) if models else [self.primary, *([self.fallback] if self.fallback else [])]
        errors: list[str] = []
        total = 0
        retryable = False
        forced_fallback = is_fallback
        for index, spec in enumerate(order):
            is_fallback = forced_fallback if forced_fallback is not None else (models is None and index > 0)
            for attempt in range(1, self.attempts_per_model + 1):
                total += 1
                started = time.monotonic()
                rec = LlmCallRecord(stage=stage, task=task, lot_id=lot_id, model=spec.model, effort=spec.effort,
                                    attempt=attempt, is_fallback=is_fallback, ok=False)
                try:
                    # by position in the default order (a fallback spec equal to the primary still goes to the
                    # fallback provider); an explicit `models` list picks by spec
                    first = index == 0 if models is None else spec == self.primary
                    provider = self.provider if first else self.fallback_provider
                    result = await provider.complete(
                        model=spec.model, messages=messages, schema=schema, schema_name=schema_name,
                        timeout=self.timeout, effort=spec.effort, max_tokens=self.max_tokens,
                    )
                    rec.resolved_model = result.resolved_model or None
                    rec.tokens_in, rec.tokens_out, rec.cost_usd = result.tokens_in, result.tokens_out, result.cost_usd
                    try:
                        payload = json.loads(result.raw_json)
                    except (TypeError, ValueError) as exc:
                        raise LlmBadOutputError("model output is not valid JSON") from exc
                    try:
                        value = parse(payload)
                    except (ValidationError, ValueError, KeyError, TypeError) as exc:
                        raise LlmBadOutputError(f"output does not match schema: {type(exc).__name__}") from exc
                except LlmTemporaryError as exc:
                    rec.error = f"temporary: {exc.detail}"
                    await self._log(rec, started)
                    errors.append(f"{spec.model}#{attempt}: {rec.error}")
                    retryable = True
                    if attempt < self.attempts_per_model:
                        delay = min(exc.retry_after or 1.0, _RETRY_AFTER_CAP_SECONDS)
                        await self._sleep(delay)
                        continue
                    break
                except (LlmBadOutputError, LlmPermanentError) as exc:
                    kind = "bad_output" if isinstance(exc, LlmBadOutputError) else "permanent"
                    rec.error = f"{kind}: {exc.detail}"
                    retryable = False
                    if isinstance(exc, LlmBadOutputError) and rec.tokens_in is None:  # billable refusal/truncation
                        rec.resolved_model = exc.resolved_model or rec.resolved_model
                        rec.tokens_in, rec.tokens_out = exc.tokens_in, exc.tokens_out
                        rec.cost_usd = exc.cost_usd if isinstance(exc.cost_usd, Decimal) else None
                    await self._log(rec, started)
                    errors.append(f"{spec.model}#{attempt}: {rec.error}")
                    break
                rec.ok = True
                call_id = await self._log(rec, started)
                return value, CallMeta(
                    model=spec.model, resolved_model=rec.resolved_model or spec.model, effort=spec.effort,
                    is_fallback=is_fallback, attempts=total, latency_ms=rec.latency_ms or 0,
                    tokens_in=rec.tokens_in, tokens_out=rec.tokens_out, cost_usd=rec.cost_usd, call_id=call_id,
                )
        raise ChainDead("; ".join(errors) or "no models configured", attempts=total, retryable=retryable)

    async def _log(self, rec: LlmCallRecord, started: float) -> int | None:
        rec.latency_ms = int((time.monotonic() - started) * 1000)
        return await self.call_log.record(rec)


def make_openrouter_client(settings: Settings) -> httpx.AsyncClient:
    return make_llm_client(
        OPENROUTER_HOSTS,
        timeout=settings.llm_timeout_seconds,
        proxy=normalize_egress_proxy_url(settings.egress_proxy_url),
    )


def make_anymodel_client(settings: Settings) -> httpx.AsyncClient:
    return make_llm_client(
        ANYMODEL_HOSTS,
        timeout=settings.llm_timeout_seconds,
        proxy=normalize_egress_proxy_url(settings.egress_proxy_url),
    )


def make_chain(
    settings: Settings,
    call_log: CallLog,
    *,
    role: Literal["small", "big"],
    client: httpx.AsyncClient | None = None,
    anymodel_client: httpx.AsyncClient | None = None,
) -> LlmChain:
    """small = Gemma (classify, justify); big = GLM Flash (read_docs, pick_sku). Fallback = the fallback model on
    OpenRouter; for big on AnyModel it is the same GLM on OpenRouter.

    `client` is an OpenRouter client, `anymodel_client` an AnyModel one: each client's host allowlist admits
    only its own provider, so the two are never shared."""
    if role == "small":
        primary = ModelSpec(settings.llm_model_small, settings.llm_small_effort)
    else:
        primary = ModelSpec(settings.llm_model_big, settings.llm_big_effort)
    openrouter = OpenRouterProvider(
        client or make_openrouter_client(settings), api_key=settings.openrouter_api_key.get_secret_value()
    )
    provider = openrouter
    fallback = ModelSpec(settings.llm_model_fallback, settings.llm_fallback_effort)
    anymodel_key = settings.anymodel_api_key.get_secret_value()
    if role == "big" and anymodel_key:
        # GLM through AnyModel; if AnyModel does not answer, the same GLM through OpenRouter (same model and answers,
        # ~13x cheaper than the general fallback model)
        fallback = ModelSpec(settings.llm_model_big, settings.llm_big_effort)
        primary = ModelSpec(settings.llm_model_big_anymodel, None)
        provider = AnyModelProvider(anymodel_client or make_anymodel_client(settings), api_key=anymodel_key)
    return LlmChain(
        provider,
        fallback_provider=openrouter,
        primary=primary,
        fallback=fallback,
        call_log=call_log,
        attempts_per_model=settings.llm_attempts_per_model,
        timeout=settings.llm_timeout_seconds,
        max_tokens=settings.llm_max_tokens,
    )
