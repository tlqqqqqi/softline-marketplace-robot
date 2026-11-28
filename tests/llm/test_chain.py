"""OpenRouter provider + chain: request shape, fallback, and one llm_calls row per attempt. No live calls."""

import json
from decimal import Decimal

import httpx
import pytest
import respx
from sqlalchemy import select, text

from mprobot.config import Settings
from mprobot.llm.calllog import DbCallLog, MemoryCallLog
from mprobot.llm.chain import ChainDead, LlmChain, ModelSpec, make_chain
from mprobot.llm.errors import LlmTemporaryError
from mprobot.llm.providers import ANYMODEL_URL, OPENROUTER_URL, AnyModelProvider, OpenRouterProvider
from mprobot.llm.sanitize import sanitize_text

SCHEMA = {
    "type": "object",
    "properties": {"is_software": {"type": "boolean"}},
    "required": ["is_software"],
    "additionalProperties": False,
}


def _ok(content: dict, model="google/gemma-4-31b-it", cost=0.000123):
    return httpx.Response(200, json={
        "model": model,
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": cost},
    })


def _chain(log, *, fallback=True, attempts=2):
    client = httpx.AsyncClient()
    provider = OpenRouterProvider(client, api_key="sk-test")

    async def no_sleep(_):
        return None

    return LlmChain(
        provider,
        primary=ModelSpec("google/gemma-4-31b-it", None),
        fallback=ModelSpec("anthropic/claude-opus-5.5", "low") if fallback else None,
        call_log=log, attempts_per_model=attempts, timeout=5, max_tokens=500, sleep=no_sleep,
    )


async def _run(chain, **kw):
    return await chain.run(
        stage="classify", task="classify", lot_id=None,
        messages=[{"role": "user", "content": "лот"}], schema=SCHEMA, schema_name="classify_v1",
        parse=lambda d: d["is_software"], **kw,
    )


@respx.mock
async def test_request_shape_and_logged_success():
    route = respx.post(OPENROUTER_URL).mock(return_value=_ok({"is_software": True}))
    log = MemoryCallLog()
    result, meta = await _run(_chain(log))
    assert result is True and meta.model == "google/gemma-4-31b-it" and not meta.is_fallback
    body = json.loads(route.calls[0].request.content)
    assert body["model"] == "google/gemma-4-31b-it"
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA
    assert "reasoning" not in body  # no effort configured for the small model
    assert route.calls[0].request.headers["authorization"] == "Bearer sk-test"
    [rec] = log.records
    assert (rec.ok, rec.tokens_in, rec.tokens_out, rec.cost_usd) == (True, 100, 20, Decimal("0.000123"))
    assert rec.stage == "classify" and rec.latency_ms is not None


@respx.mock
async def test_bad_output_falls_back_with_effort_and_every_attempt_is_logged():
    route = respx.post(OPENROUTER_URL).mock(side_effect=[
        httpx.Response(200, json={
            "model": "m", "choices": [{"finish_reason": "stop", "message": {"content": "nope"}}]}),
        _ok({"is_software": False}, model="anthropic/claude-opus-5.5"),
    ])
    log = MemoryCallLog()
    result, meta = await _run(_chain(log))
    assert result is False and meta.is_fallback
    assert json.loads(route.calls[1].request.content)["reasoning"] == {"effort": "low"}
    assert [(r.model, r.ok, r.is_fallback) for r in log.records] == [
        ("google/gemma-4-31b-it", False, False), ("anthropic/claude-opus-5.5", True, True)]
    assert "JSON" in log.records[0].error


@respx.mock
async def test_temporary_errors_retry_then_fallback_then_dead():
    respx.post(OPENROUTER_URL).mock(return_value=httpx.Response(503, json={"error": {"code": 503}}))
    log = MemoryCallLog()
    with pytest.raises(ChainDead):
        await _run(_chain(log))
    assert len(log.records) == 4 and not any(r.ok for r in log.records)
    assert [r.attempt for r in log.records] == [1, 2, 1, 2]


@respx.mock
async def test_schema_mismatch_in_parse_is_bad_output():
    respx.post(OPENROUTER_URL).mock(return_value=_ok({"other": 1}))
    log = MemoryCallLog()
    with pytest.raises(ChainDead):
        await _run(_chain(log, fallback=False, attempts=1))
    assert log.records[0].ok is False


@respx.mock
async def test_explicit_model_list_overrides_the_chain():
    route = respx.post(OPENROUTER_URL).mock(return_value=_ok({"is_software": True}, model="anthropic/claude-opus-5.5"))
    log = MemoryCallLog()
    await _run(_chain(log), models=[ModelSpec("anthropic/claude-opus-5.5", "low")])
    assert json.loads(route.calls[0].request.content)["model"] == "anthropic/claude-opus-5.5"


@respx.mock
async def test_429_is_temporary_with_retry_after():
    respx.post(OPENROUTER_URL).respond(429, headers={"Retry-After": "3"}, json={"error": {"code": 429}})
    provider = OpenRouterProvider(httpx.AsyncClient(), api_key="k")
    with pytest.raises(LlmTemporaryError) as info:
        await provider.complete(model="m", messages=[], schema=SCHEMA, schema_name="s", timeout=1)
    assert info.value.retry_after == 3.0


def test_make_chain_uses_settings_roles():
    s = Settings(_env_file=None, openrouter_api_key="k")
    small = make_chain(s, MemoryCallLog(), role="small")
    big = make_chain(s, MemoryCallLog(), role="big")
    assert small.primary == ModelSpec("google/gemma-4-31b-it", None)
    assert big.primary == ModelSpec("z-ai/glm-5.3-flash", "low")
    assert small.fallback == big.fallback == ModelSpec("google/gemini-4-carbon", "low")


def test_big_role_goes_to_anymodel_when_its_key_is_set():
    s = Settings(_env_file=None, openrouter_api_key="k", anymodel_api_key="am")
    big = make_chain(s, MemoryCallLog(), role="big")
    small = make_chain(s, MemoryCallLog(), role="small")
    assert isinstance(big.provider, AnyModelProvider) and big.primary == ModelSpec("glm/glm-5.3-flash", None)
    assert type(big.fallback_provider) is OpenRouterProvider
    assert big.fallback == ModelSpec("z-ai/glm-5.3-flash", "low")  # same GLM, other provider
    assert type(small.provider) is OpenRouterProvider
    assert small.fallback == ModelSpec("google/gemini-4-carbon", "low")


@respx.mock
async def test_anymodel_primary_openrouter_fallback():
    am = respx.post(ANYMODEL_URL).respond(402, json={"error": {"code": "insufficient_balance"}})
    orr = respx.post(OPENROUTER_URL).mock(return_value=_ok({"is_software": True}, model="google/gemini-4-carbon"))

    async def no_sleep(_):
        return None

    log = MemoryCallLog()
    chain = LlmChain(AnyModelProvider(httpx.AsyncClient(), api_key="am"),
                     fallback_provider=OpenRouterProvider(httpx.AsyncClient(), api_key="k"),
                     primary=ModelSpec("glm/glm-5.3-flash", None), fallback=ModelSpec("google/gemini-4-carbon", "low"),
                     call_log=log, attempts_per_model=1, timeout=5, max_tokens=500, sleep=no_sleep)
    value, meta = await _run(chain)
    assert value is True and meta.is_fallback
    body = json.loads(am.calls[0].request.content)
    assert body["model"] == "glm/glm-5.3-flash" and "usage" not in body and "provider" not in body
    assert "reasoning" not in body and body["response_format"]["type"] == "json_schema"
    assert json.loads(orr.calls[0].request.content)["model"] == "google/gemini-4-carbon"


@respx.mock
async def test_fallback_with_the_same_model_spec_still_goes_to_the_fallback_provider():
    am = respx.post(ANYMODEL_URL).respond(402, json={"error": {"code": "insufficient_balance"}})
    orr = respx.post(OPENROUTER_URL).mock(return_value=_ok({"is_software": True}, model="glm/glm-5.3"))

    async def no_sleep(_):
        return None

    spec = ModelSpec("glm/glm-5.3", None)  # both big-model ids configured alike, no effort: equal specs
    chain = LlmChain(AnyModelProvider(httpx.AsyncClient(), api_key="am"),
                     fallback_provider=OpenRouterProvider(httpx.AsyncClient(), api_key="k"),
                     primary=spec, fallback=ModelSpec("glm/glm-5.3", None),
                     call_log=MemoryCallLog(), attempts_per_model=1, timeout=5, max_tokens=500, sleep=no_sleep)
    value, meta = await _run(chain)
    assert value is True and meta.is_fallback
    assert am.call_count == 1 and orr.call_count == 1


def test_sanitize_strips_controls_and_caps():
    assert sanitize_text("a‮b\x00c   d", max_chars=100) == "abc d"
    assert sanitize_text("x" * 10, max_chars=5) == "xxxx…"


@respx.mock
async def test_db_call_log_writes_llm_calls_rows(session_factory):
    async with session_factory() as s, s.begin():
        await s.execute(text("INSERT INTO platforms (name, title, transport) VALUES ('p', 'P', 'direct')"))
        lot_id = (await s.execute(text(
            "INSERT INTO lots (platform, external_id, url, title, content_hash) "
            "VALUES ('p', '1', 'https://x', 't', 'h') RETURNING id"))).scalar_one()
    respx.post(OPENROUTER_URL).mock(side_effect=[httpx.Response(500), _ok({"is_software": True})])
    chain = _chain(DbCallLog(session_factory))
    _, meta = await chain.run(
        stage="classify", task="classify", lot_id=lot_id, messages=[], schema=SCHEMA,
        schema_name="c", parse=lambda d: d["is_software"])
    from mprobot.db.models import LlmCall

    async with session_factory() as s:
        rows = (await s.execute(select(LlmCall).order_by(LlmCall.id))).scalars().all()
    assert [(r.ok, r.attempt, r.lot_id) for r in rows] == [(False, 1, lot_id), (True, 2, lot_id)]
    assert rows[1].cost_usd == Decimal("0.000123") and rows[1].tokens_in == 100
    assert meta.call_id == rows[1].id
