"""The worker's own chains (no injected factory) with AnyModel on the big role."""

import json

import httpx
import respx
from llm_helpers import ok
from sqlalchemy import select
from test_stage_llm import _catalog, _lot, _passes, _shortlist_fn

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.core.stage_llm import match_stage
from mprobot.db.models import Match
from mprobot.llm.providers import ANYMODEL_URL, OPENROUTER_URL

AM_SETTINGS = Settings(_env_file=None, openrouter_api_key="sk-test", anymodel_api_key="am-test",
                       llm_attempts_per_model=1)


def _down():
    return httpx.Response(503, json={"error": {"code": "upstream_down"}})


@respx.mock
async def test_worker_chains_send_the_big_role_to_anymodel(db_session):
    am = respx.post(ANYMODEL_URL).mock(return_value=ok({"offer_id": "OF-1", "confidence": 0.95, "reason": "да"},
                                                       model="glm/glm-5.3-flash"))
    orr = respx.post(OPENROUTER_URL)
    lot = await _lot(db_session, stage=stages.DOCS_READ)
    await _catalog(db_session)
    await match_stage(db_session, lot, AM_SETTINGS, shortlist=_shortlist_fn([]), validate=_passes)
    assert am.call_count == 1 and not orr.called
    assert (await db_session.execute(select(Match))).scalar_one().offer_id == "OF-1"


@respx.mock
async def test_worker_chains_fall_back_to_openrouter_when_anymodel_fails(db_session):
    am = respx.post(ANYMODEL_URL).respond(402, json={"error": {"code": "insufficient_balance"}})
    orr = respx.post(OPENROUTER_URL).mock(return_value=ok({"offer_id": "OF-2", "confidence": 0.95, "reason": "да"},
                                                          model="z-ai/glm-5.3-flash"))
    lot = await _lot(db_session, stage=stages.DOCS_READ)
    await _catalog(db_session)
    await match_stage(db_session, lot, AM_SETTINGS, shortlist=_shortlist_fn([]), validate=_passes)
    assert am.call_count == 1 and orr.call_count == 1
    # the same GLM through OpenRouter, not the general fallback model
    assert json.loads(orr.calls[0].request.content)["model"] == "z-ai/glm-5.3-flash"
    assert (await db_session.execute(select(Match))).scalar_one().offer_id == "OF-2"


@respx.mock
async def test_match_budget_is_shared_by_anymodel_and_the_openrouter_fallback(db_session, monkeypatch):
    import mprobot.core.stage_llm as stage_llm

    monkeypatch.setattr(stage_llm, "MATCH_CALL_BUDGET", 3)
    am = respx.post(ANYMODEL_URL).mock(side_effect=lambda request: _down())
    orr = respx.post(OPENROUTER_URL).mock(side_effect=lambda request: _down())
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=("KES 1", "KES 2"))
    lot.stage_attempts = 2  # the last attempt: an outage records the item instead of retrying the stage
    await _catalog(db_session)
    await match_stage(db_session, lot, AM_SETTINGS, shortlist=_shortlist_fn([]), validate=_passes)
    assert am.call_count + orr.call_count == 3  # AM, OR for item 1; AM for item 2; the 4th never sent
    matches = (await db_session.execute(select(Match))).scalars().all()
    assert len(matches) == 2 and all(m.needs_check and m.offer_id is None for m in matches)
