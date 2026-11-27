"""Retro ingest: a past СберB2B need (the jury's lot 43005583) through the whole pipeline, LLM and catalog stubbed."""

import tempfile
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
from mprobot.db.models import CatalogSku, Deal, Lot, LotItem
from mprobot.llm.calllog import MemoryCallLog
from mprobot.llm.providers import OPENROUTER_URL
from mprobot.sources.platforms.utp_sbast import UtpSbastSource
from mprobot.web import views

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "sberb2b"
NEED = "e942be4d-169d-436a-acb6-ad100d096d39"
GOODS = "https://sberb2b.ru/request/api/a47d53e2-f459-4118-af4a-493166b70de7/get-from-description-goods-items/customer"
# КП files go to a temp dir, never into the checkout
SETTINGS = Settings(_env_file=None, openrouter_api_key="sk-test", data_dir=tempfile.mkdtemp(prefix="retro-kp-"))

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
    assert crit["C2"]["state"] == "pass"  # «по договору» without a customer file: the СберB2B contract template
    assert crit["C3"]["state"] == "pass"  # the ТЗ is the one card position, no extra requirements or files
    assert crit["C4"]["state"] == "pass"
    assert crit["C5"]["state"] == "pass"  # 750 x 600 = 450 000 with VAT 0 within 491 167,50
    assert deal.met == 5 and deal.review_required is False
    assert all(lot.hard_checks[k] == "pass" for k in ("H1", "H2", "H3", "H4", "H5"))
    # 5/5: the automatic КП is issued, its deadline judged at the retro clock
    assert lot.raw["retro_clock"] == result.clock.isoformat()
    assert result.met == 5 and "issued" in (result.kp or ""), result.kp

    # the deal is marked retro in the API; it stays out of the working deal list (public showcase only)
    assert detail.retro is True
    assert [d for d in listing.items if d.id == deal.id] == []

    text = retro.format_result(result)
    assert "РЕТРО" in text and "5/5" in text and "C1 pass" in text and "C2 pass" in text


async def test_rerun_is_idempotent_and_never_joins_the_live_worker_meanwhile(session_factory):
    await _catalog(session_factory)
    with respx.mock(assert_all_called=False) as router:
        await _run(session_factory, router)
    with respx.mock(assert_all_called=False) as router:
        [again] = await _run(session_factory, router)
    async with session_factory() as s:
        lots = (await s.execute(select(Lot).where(Lot.external_id == NEED))).scalars().all()
        deals = (await s.execute(select(Deal))).scalars().all()
    assert len(lots) == 1 and len(deals) == 1 and again.met == 5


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


def test_cli_reference_flag_and_mark_commands():
    args = retro.parse_args(["sberb2b", "--reference", "43005583", "12905116"])
    assert args.reference is True and args.ids == ["43005583", "12905116"]
    assert retro.parse_args(["sberb2b", "43005583"]).reference is False
    args = retro.parse_args(["unmark", "7", "8"])
    assert args.command == "unmark" and args.lot_ids == [7, 8]
    assert retro.parse_args(["mark", "7"]).command == "mark"
    with pytest.raises(SystemExit):
        retro.parse_args(["unmark", "abc"])


async def test_reference_run_marks_the_lot_for_the_showcase_and_unmark_takes_it_out(session_factory):
    await _catalog(session_factory)
    with respx.mock(assert_all_called=False) as router:
        _mock_card(router)
        router.post(OPENROUTER_URL).mock(side_effect=[
            ok(CLS, model=SMALL),
            ok({"offer_id": "OF-KSWG", "confidence": 0.95, "reason": "артикул совпадает"}),
        ])
        async with httpx.AsyncClient() as client:
            source = UtpSbastSource(client, queries=("лицензии",), wait=wait_none())
            [result] = await retro.run_retro(session_factory, SETTINGS, source, ["43005583"], reference=True,
                                             chain_factory=_factory, shortlist=_shortlist, validate=_passes,
                                             fetch_texts=None)
    assert result.error is None and result.reference is True
    assert "витрин" in retro.format_result(result)
    async with session_factory() as s:
        lot = await s.get(Lot, result.lot_id)
        assert lot.raw["reference"] is True and lot.raw["retro"] is True

    assert await retro.set_reference(session_factory, [result.lot_id], False) == {result.lot_id: "снята с витрины"}
    async with session_factory() as s:
        assert "reference" not in (await s.get(Lot, result.lot_id)).raw
    assert await retro.set_reference(session_factory, [result.lot_id], True) == {result.lot_id: "на витрине"}
    async with session_factory() as s:
        assert (await s.get(Lot, result.lot_id)).raw["reference"] is True
    assert await retro.set_reference(session_factory, [999999], False) == {999999: "нет такой закупки"}


async def test_a_run_without_the_flag_keeps_an_existing_mark(session_factory):
    await _catalog(session_factory)
    with respx.mock(assert_all_called=False) as router:
        [first] = await _run(session_factory, router)
    await retro.set_reference(session_factory, [first.lot_id], True)
    with respx.mock(assert_all_called=False) as router:
        [again] = await _run(session_factory, router)
    async with session_factory() as s:
        assert (await s.get(Lot, again.lot_id)).raw["reference"] is True


async def test_mark_refuses_a_live_lot(session_factory):
    from mprobot.core.runner import ensure_platform
    from mprobot.sources.platforms.utp_sbast import DESCRIPTOR

    async with session_factory() as s, s.begin():
        await ensure_platform(s, DESCRIPTOR)
        lot = Lot(platform="utp_sbast", external_id="LIVE-1", url="https://sberb2b.ru/needs/live", title="Живой лот",
                  content_hash="0" * 64)
        s.add(lot)
        await s.flush()
        lot_id = lot.id
    out = await retro.set_reference(session_factory, [lot_id], True)
    assert out == {lot_id: "не ретро-закупка: на витрину не ставится"}
    async with session_factory() as s:
        assert "reference" not in ((await s.get(Lot, lot_id)).raw or {})
