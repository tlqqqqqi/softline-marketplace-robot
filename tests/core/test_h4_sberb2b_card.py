"""H4 on СберB2B from a card-shaped need: a structured МСП restriction on the card survives into raw and beats the
LLM. The captured cards (43005583, 8414bfbb) carry no МСП field; the flagged needs below add one to a real card."""

from __future__ import annotations

import copy
import html
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.core.models import LotCandidate
from mprobot.core.rule_config import RuleConfig
from mprobot.core.score import Facts, LotView, hard_filters
from mprobot.sources.platforms import _sberb2b as sb
from mprobot.sources.platforms.utp_sbast import UtpSbastSource

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "sberb2b"
NEED_43 = "e942be4d-169d-436a-acb6-ad100d096d39"
NC_43 = "a47d53e2-f459-4118-af4a-493166b70de7"
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
LLM_SAYS_OPEN = Facts(msp_only=False)


def _need() -> dict:
    return sb.need_from_html((FIX / "need-43005583.html").read_bytes())


def _goods() -> list[dict]:
    return sb.goods_from_json(json.loads((FIX / "goods-a47d53e2.json").read_bytes()))


def _h4(lot, facts=None):
    return hard_filters(LotView.from_candidate(lot), facts, NOW, RuleConfig())["H4"]


def test_real_card_without_a_restriction_passes():
    lot = sb.lot_from_need(_need(), _goods(), platform="utp_sbast")
    assert "is_smp" not in lot.raw and lot.msp_only is None
    assert _h4(lot).state == "pass"


@pytest.mark.parametrize("where,key", [(None, "is_smp"), (None, "msp_only"), ("need_condition", "is_smp")])
def test_card_msp_flag_is_kept_and_beats_an_llm_false(where, key):
    need = copy.deepcopy(_need())
    (need[where] if where else need)[key] = True
    lot = sb.lot_from_need(need, _goods(), platform="utp_sbast")
    assert lot.raw["is_smp"] is True and lot.msp_only is True
    h4 = _h4(lot, LLM_SAYS_OPEN)
    assert h4.state == "fail", h4.why


def test_raw_flag_beats_an_llm_false_on_a_stored_row():
    lot = sb.lot_from_need(_need(), _goods(), platform="utp_sbast")
    row = replace(lot, raw={**lot.raw, "is_smp": True})
    assert _h4(row, LLM_SAYS_OPEN).state == "fail"


@pytest.mark.asyncio
async def test_fetch_card_keeps_a_card_restriction_when_the_listing_says_nothing():
    need = copy.deepcopy(_need())
    need["is_smp"] = True
    page = f'<html><div :need="{html.escape(json.dumps(need, ensure_ascii=False), quote=True)}"></div></html>'
    assert sb.need_from_html(page.encode())["is_smp"] is True  # the page shape the parser reads
    listing = LotCandidate(platform="utp_sbast", external_id=NEED_43, url=f"https://sberb2b.ru/needs/{NEED_43}",
                           title="t", raw={"feed": "sberb2b"}, msp_only=None)
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        router.get(f"https://sberb2b.ru/needs/{NEED_43}").mock(return_value=httpx.Response(200, content=page.encode()))
        router.get(f"https://sberb2b.ru/request/api/{NC_43}/get-from-description-goods-items/customer").mock(
            return_value=httpx.Response(200, content=(FIX / "goods-a47d53e2.json").read_bytes()))
        lot = await UtpSbastSource(client, queries=("лицензии",), wait=wait_none()).fetch_card(listing)
    assert lot.msp_only is True and lot.raw["is_smp"] is True
    assert _h4(lot, LLM_SAYS_OPEN).state == "fail"
