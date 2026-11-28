"""Automatic КП guards: an НМЦ of unknown VAT basis is read with VAT, and the cost check uses the current cost
(the quote's catalog prices minus the vendor discount), not the cost stored at scoring time."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import update

from mprobot.config import Settings
from mprobot.db.models import CatalogSku, Deal, Lot, LotItem, Match, Platform
from mprobot.kp.quote import BELOW_COST, QuoteError, create_quote, nmc_cap_problems
from mprobot.kp.render import issue_quote

D = Decimal
TODAY = date(2026, 11, 27)


async def _seed(session, *, price, vat, includes, nmc, nmc_with_vat, cost) -> int:
    session.add(Platform(name="utp_sbast", title="Сбербанк-АСТ", transport="direct"))
    await session.flush()
    lot = Lot(platform="utp_sbast", external_id="1", url="https://x/1", title="ПО", customer_name="ООО «Ромашка»",
              content_hash="h1", nmc=nmc, nmc_with_vat=nmc_with_vat, currency="RUB", raw={"feed": "sberb2b"},
              kp_deadline=datetime.now(UTC) + timedelta(days=3))
    session.add(lot)
    await session.flush()
    item = LotItem(lot_id=lot.id, position=0, name="Лицензия", qty=D("1"), unit="шт")
    session.add(item)
    session.add(CatalogSku(offer_id="o1", sku="SKU1", sku_norm="SKU1", name="Лицензия", vendor="Acme",
                           price=price, vat=vat, price_includes_vat=includes))
    await session.flush()
    session.add(Match(lot_item_id=item.id, offer_id="o1", confidence=D("0.95"), method="article", needs_check=False))
    deal = Deal(lot_id=lot.id, met=5, criteria={"C5": {"state": "pass", "title": "Есть в каталоге", "why": "x",
                                                       "flags": []}}, cost_ex_vat=cost)
    session.add(deal)
    await session.flush()
    return deal.id


async def _set_price(session, price) -> None:
    await session.execute(update(CatalogSku).where(CatalogSku.offer_id == "o1").values(price=price))
    await session.flush()


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, _env_file=None)


async def test_unknown_nmc_basis_auto_quote_fits_the_nmc_with_vat(db_session, settings):
    # net 90, gross 109.80 against an НМЦ of 100 whose VAT basis is unknown
    deal_id = await _seed(db_session, price=D("90"), vat=D("0.22"), includes=False, nmc=D("100"),
                          nmc_with_vat=None, cost=D("76.50"))
    quote = await create_quote(db_session, deal_id, settings, today=TODAY)  # capped on the with-VAT reading
    assert D("99") < quote.total_with_vat <= D("100")
    await issue_quote(db_session, quote, settings, pdf=False)


async def test_issue_guard_reads_an_unknown_basis_nmc_with_vat(db_session, settings):
    deal_id = await _seed(db_session, price=D("90"), vat=D("0.22"), includes=False, nmc=D("100"),
                          nmc_with_vat=None, cost=D("76.50"))
    deal = await db_session.get(Deal, deal_id)
    lot = await db_session.get(Lot, deal.lot_id)
    problems = nmc_cap_problems(deal, lot, D("90"), D("109.80"), D("76.50"))
    assert any("НМЦ" in p for p in problems)
    assert not nmc_cap_problems(deal, lot, D("81.96"), D("99.99"), D("76.50"))


async def test_catalog_rise_refuses_an_auto_quote_below_current_cost(db_session, settings):
    # scored at 100 (cost 85 after the 15% vendor discount), the store price is now 140: cost 119 > НМЦ 110
    deal_id = await _seed(db_session, price=D("100"), vat=D("0"), includes=True, nmc=D("110"),
                          nmc_with_vat=True, cost=D("85"))
    await _set_price(db_session, D("140"))
    with pytest.raises(QuoteError, match=BELOW_COST):
        await create_quote(db_session, deal_id, settings, today=TODAY)


async def test_catalog_fall_keeps_an_affordable_auto_quote(db_session, settings):
    # scored at 140 (stale cost 119), the store price is now 100: cost 85, the КП at 100 is within НМЦ 110
    deal_id = await _seed(db_session, price=D("140"), vat=D("0"), includes=True, nmc=D("110"),
                          nmc_with_vat=True, cost=D("119"))
    await _set_price(db_session, D("100"))
    quote = await create_quote(db_session, deal_id, settings, today=TODAY)
    assert quote.total_with_vat == D("100.00")
    files = await issue_quote(db_session, quote, settings, pdf=False)
    assert {f.kind for f in files} == {"docx"}


async def test_issue_refuses_a_manager_quote_below_current_cost(db_session, settings):
    # stale cost 85; the quote is priced from 140 (cost 119) with a 25% discount: 105 is below cost
    deal_id = await _seed(db_session, price=D("100"), vat=D("0"), includes=True, nmc=D("200"),
                          nmc_with_vat=True, cost=D("85"))
    await _set_price(db_session, D("140"))
    quote = await create_quote(db_session, deal_id, settings, source="manager", discount_pct=D("25"), today=TODAY)
    assert quote.total_ex_vat == D("105.00")
    with pytest.raises(QuoteError, match=BELOW_COST):
        await issue_quote(db_session, quote, settings, pdf=False)


async def test_issue_uses_the_catalog_price_now_not_the_draft_snapshot(db_session, settings):
    # drafted at 100 (cost 85 after the 15% vendor discount); the store price rises to 140: cost 119 > 100
    deal_id = await _seed(db_session, price=D("100"), vat=D("0"), includes=True, nmc=D("200"),
                          nmc_with_vat=True, cost=D("85"))
    quote = await create_quote(db_session, deal_id, settings, source="manager", today=TODAY)
    assert quote.total_ex_vat == D("100.00")
    await _set_price(db_session, D("140"))
    with pytest.raises(QuoteError, match=f"{BELOW_COST} 119"):
        await issue_quote(db_session, quote, settings, pdf=False)


def test_unknown_cost_blocks_an_automatic_kp_even_when_not_priced_down():
    deal = Deal(criteria={"C5": {"state": "pass", "flags": []}})
    lot = Lot(nmc=D("1000"), nmc_with_vat=True, currency="RUB")
    problems = nmc_cap_problems(deal, lot, D("500"), D("500"), None)
    assert any("себестоимость не определена" in p for p in problems)


async def test_a_withdrawn_offer_has_no_current_cost(db_session):
    from mprobot.kp.quote import current_cost, item_lines

    deal_id = await _seed(db_session, price=D("100"), vat=D("0"), includes=True, nmc=D("1000"), nmc_with_vat=True,
                          cost=D("85"))
    lot_id = (await db_session.get(Deal, deal_id)).lot_id
    _, lines = await item_lines(db_session, lot_id, None)
    assert await current_cost(db_session, Settings(_env_file=None), lines) is not None
    await db_session.execute(update(CatalogSku).where(CatalogSku.offer_id == "o1").values(active=False))
    assert await current_cost(db_session, Settings(_env_file=None), lines) is None
