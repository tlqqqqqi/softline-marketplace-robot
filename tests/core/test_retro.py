"""Retro ingest: a past СберB2B need (the jury's lot 43005583) through the whole pipeline, LLM and catalog stubbed."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from llm_helpers import BIG, SMALL, make_test_chain, ok
from sqlalchemy import select
from tenacity import wait_none

from mprobot import retro
from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import CatalogSku, Deal, Lot, LotItem
from mprobot.llm.calllog import MemoryCallLog
from mprobot.llm.providers import OPENROUTER_URL
from mprobot.sources.platforms.utp_sbast import UtpSbastSource
from mprobot.web import views

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "sberb2b"
NEED = "e942be4d-169d-436a-acb6-ad100d096d39"
GOODS = "https://sberb2b.ru/request/api/a47d53e2-f459-4118-af4a-493166b70de7/get-from-description-goods-items/customer"
SETTINGS = Settings(_env_file=None, openrouter_api_key="sk-test")

# the classifier sees the card texts; payment and contract here are deliberately vague: the card facts decide
CLS = {
    "is_software": True, "vendor": "Kaspersky", "payment_type": "unknown", "payment_days": None,
    "contract_format": "unknown", "kp_only": None, "msp_only": False, "kp_validity_min_days": None,
    "delivery_days": None, "risks": [], "evidence": [],
}


class _Log(MemoryCallLog):
    async def record(self, rec):
        await super().record(rec)
        return None


def _factory(role):
    return make_test_chain(_Log(), primary=SMALL if role == "small" else BIG, effort=None if role == "small" else "low")


async def _shortlist(session, item_text, qty, vendor_hint=None, limit=20):
    return [{"offer_id": "OF-KSWG", "sku": "KL4413RAUFR", "name": "Kaspersky Security для интернет-шлюзов 500-999",
             "vendor": "Kaspersky", "price": Decimal("600.00"), "vat": Decimal("0"), "min_qty": 500,
             "max_qty": 999, "score": 0.9}]


def _passes(item_text, qty, offer):
    return "pass", []


def _mock_card(router):
    router.get("https://sberb2b.ru/needs/43005583").mock(
        return_value=httpx.Response(200, content=(FIX / "need-43005583.html").read_bytes()))
    router.get(GOODS).mock(return_value=httpx.Response(200, content=(FIX / "goods-a47d53e2.json").read_bytes()))


async def _catalog(sf):
    async with sf() as s, s.begin():
        s.add(CatalogSku(offer_id="OF-KSWG", sku="KL4413RAUFR", sku_norm="KL4413RAUFR", vendor="Kaspersky",
                         vendor_slug="kaspersky", name="Kaspersky Security для интернет-шлюзов 500-999",
                         price=Decimal("600.00"), vat=Decimal("0"), price_includes_vat=True, currency="RUB"))


async def _run(sf, router):
    _mock_card(router)
    router.post(OPENROUTER_URL).mock(side_effect=[
        ok(CLS, model=SMALL),
        ok({"offer_id": "OF-KSWG", "confidence": 0.95, "reason": "артикул KL4413RAUFR совпадает"}),
    ])
    async with httpx.AsyncClient() as client:
        source = UtpSbastSource(client, queries=("лицензии",), wait=wait_none())
        return await retro.run_retro(sf, SETTINGS, source, ["43005583"], chain_factory=_factory,
                                     shortlist=_shortlist, validate=_passes, fetch_texts=None)


async def test_jury_lot_43005583_end_to_end(session_factory):
    await _catalog(session_factory)
    with respx.mock(assert_all_called=True) as router:
        [result] = await _run(session_factory, router)

    async with session_factory() as s:
        lot = (await s.execute(select(Lot).where(Lot.external_id == NEED))).scalar_one()
        items = (await s.execute(select(LotItem).where(LotItem.lot_id == lot.id))).scalars().all()
        deal = (await s.execute(select(Deal).where(Deal.lot_id == lot.id))).scalar_one()
        detail = await views.deal_detail(s, deal.id)
        listing = await views.list_deals(s, 0)

    # card data landed on the lot
    assert lot.platform == "utp_sbast" and lot.raw["feed"] == "sberb2b" and lot.raw["retro"] is True
    assert lot.customer_inn == "3900000111" and lot.nmc == Decimal("491167.50") and lot.nmc_with_vat is True
    [item] = items
    assert item.qty == Decimal("750.000") and item.unit_price == Decimal("654.89") and "KL4413RAUFR" in item.name

    # judged as of publication + 1 h: 12.10 10:58:52 MSK -> deadline 14.10 15:00 MSK is ~51 h away
    assert result.clock == datetime(2026, 10, 12, 8, 58, 52, tzinfo=UTC)
    crit = deal.criteria
    assert crit["C1"]["state"] == "pass" and crit["C1"]["why"] == "предоплата"
    assert crit["C1"]["evidence"]["source"] == "card"
    assert crit["C2"]["state"] == "unknown"  # «по договору», the customer attached no contract: form not disclosed
    assert crit["C3"]["state"] == "pass"  # the ТЗ is the one card position, no extra requirements or files
    assert crit["C4"]["state"] == "pass"
    assert crit["C5"]["state"] == "pass"  # 750 x 600 = 450 000 with VAT 0 within 491 167,50
    assert deal.met == 4 and deal.review_required is False
    assert all(lot.hard_checks[k] == "pass" for k in ("H1", "H2", "H3", "H4", "H5"))
    # 4/5: no automatic КП (only 5/5); the lot finished the КП step
    assert lot.stage == stages.KP_READY and deal.kp_status == "none"
    assert result.met == 4 and "автоматическое КП только для 5/5" in result.kp

    # the deal is marked retro in the API and still listed although its deadline passed
    assert detail.retro is True
    assert [d.retro for d in listing.items if d.id == deal.id] == [True]

    text = retro.format_result(result)
    assert "РЕТРО" in text and "4/5" in text and "C1 pass" in text and "C2 unknown" in text


async def test_rerun_is_idempotent_and_never_joins_the_live_worker_meanwhile(session_factory):
    await _catalog(session_factory)
    with respx.mock(assert_all_called=False) as router:
        await _run(session_factory, router)
    with respx.mock(assert_all_called=False) as router:
        [again] = await _run(session_factory, router)
    async with session_factory() as s:
        lots = (await s.execute(select(Lot).where(Lot.external_id == NEED))).scalars().all()
        deals = (await s.execute(select(Deal))).scalars().all()
    assert len(lots) == 1 and len(deals) == 1 and again.met == 4


async def test_a_card_that_cannot_be_read_is_reported_not_raised(session_factory):
    with respx.mock(assert_all_called=False) as router:
        router.get("https://sberb2b.ru/needs/43005583").mock(return_value=httpx.Response(404))
        async with httpx.AsyncClient() as client:
            source = UtpSbastSource(client, queries=("лицензии",), wait=wait_none())
            [result] = await retro.run_retro(session_factory, SETTINGS, source, ["43005583"])
    assert result.error and "404" in result.error
    assert "ошибка" in retro.format_result(result)


def test_cli_rejects_an_unknown_feed():
    with pytest.raises(SystemExit):
        retro.parse_args(["zakupki", "1"])
    args = retro.parse_args(["sberb2b", "43005583", "59268664"])
    assert args.ids == ["43005583", "59268664"] and args.hours_after == 1.0


def test_clock_is_publication_plus_offset():
    published = datetime(2026, 10, 12, 7, 58, 52, tzinfo=UTC)
    assert retro.retro_clock(published, 1.0) == published + timedelta(hours=1)
