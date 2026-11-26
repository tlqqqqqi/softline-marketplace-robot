"""Recorded-response helpers for LLM task tests (respx on OPENROUTER_URL, no live calls)."""

from __future__ import annotations

import json

import httpx

from mprobot.llm.calllog import MemoryCallLog
from mprobot.llm.chain import LlmChain, ModelSpec
from mprobot.llm.providers import OpenRouterProvider

SMALL = "google/gemma-4-31b-it"
BIG = "z-ai/glm-5.3-flash"
FALLBACK = "anthropic/claude-opus-5.5"


def ok(content: dict | str, model: str = BIG, cost: float = 0.0001) -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return httpx.Response(200, json={
        "model": model,
        "choices": [{"finish_reason": "stop", "message": {"content": text}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": cost},
    })


def refusal(model: str = BIG) -> httpx.Response:
    return httpx.Response(200, json={
        "model": model,
        "choices": [{"finish_reason": "stop", "message": {"content": None, "refusal": "I can't help with that"}}],
    })


def make_test_chain(log: MemoryCallLog, primary: str = BIG, effort: str | None = "low",
                    client: httpx.AsyncClient | None = None) -> LlmChain:
    async def no_sleep(_):
        return None

    return LlmChain(
        OpenRouterProvider(client or httpx.AsyncClient(), api_key="sk-test"),
        primary=ModelSpec(primary, effort),
        fallback=ModelSpec(FALLBACK, "low"),
        call_log=log, attempts_per_model=1, timeout=5, max_tokens=500, sleep=no_sleep,
    )


def bodies(route) -> list[dict]:
    return [json.loads(call.request.content) for call in route.calls]
