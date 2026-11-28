"""КП priced down to the НМЦ when scoring passed C5 on cost (catalog list price above the НМЦ)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from mprobot.config import Settings
from mprobot.core.score import FLAG_NMC_CAPPED
from mprobot.db.models import CatalogSku, Deal, Lot, LotItem, Match, Platform, Setting
from mprobot.kp.quote import QuoteError, create_quote, edit_prices, quote_out
from mprobot.kp.readiness import kp_notes
from mprobot.kp.render import issue_quote

D = Decimal
TODAY = date(2026, 11, 27)
NMC = D("491167.50")  # СберB2B lot 43005583


async def _seed(session, *, flags, nmc=NMC, nmc_with_vat=True, cost=D("345658.88")) -> int:
    session.add(Platform(name="utp_sbast", title="Сбербанк-АСТ", transport="direct"))
    await session.flush()
    lot = Lot(platform="utp_sbast", external_id="43005583", url="https://x/43005583", title="Kaspersky",
              customer_name="ООО «Ромашка»", content_hash="h1", nmc=nmc, nmc_with_vat=nmc_with_vat,
              currency="RUB", raw={"feed": "sberb2b"}, kp_deadline=datetime.now(UTC) + timedelta(days=3))
    session.add(lot)
    await session.flush()
    item = LotItem(lot_id=lot.id, position=0, name="Kaspersky Endpoint Security", qty=D("750"), unit="шт")
    session.add(item)
    session.add(CatalogSku(offer_id="kl", sku="KL4413RATFR", sku_norm="KL4413RATFR", name="Kaspersky KES",
                           price=D("542.21"), vat=D("0.22"), price_includes_vat=False))
    await session.flush()
    session.add(Match(lot_item_id=item.id, offer_id="kl", confidence=D("0.95"), method="article", needs_check=False))
    deal = Deal(lot_id=lot.id, met=5, criteria={"C5": {"state": "pass", "title": "Есть в каталоге", "why": "x",
                                                       "flags": flags}}, cost_ex_vat=cost)
    session.add(deal)
    await session.flush()
    return deal.id


async def _discount(session, pct: str) -> None:
    """The vendor discount our cost is computed with (the current cost, not the one stored at scoring)."""
    await session.merge(Setting(key="default_discount_pct", value=pct))
    await session.flush()


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, _env_file=None)


async def test_capped_quote_total_fits_the_nmc_and_issues(db_session, settings):
    deal_id = await _seed(db_session, flags=[FLAG_NMC_CAPPED])
    quote = await create_quote(db_session, deal_id, settings, today=TODAY)
    out = await quote_out(db_session, quote)
    assert out.total_with_vat <= NMC
    assert out.total_with_vat > NMC * D("0.999")  # reduced proportionally, not slashed
    assert out.lines[0].catalog_price == D("542.21")  # the catalog snapshot is kept
    assert out.lines[0].unit_price < D("542.21")
    assert FLAG_NMC_CAPPED in quote.note
    notes = await kp_notes(db_session, deal_id)
    assert any(n.field == "nmc_cap" and "цена снижена до НМЦ" in n.label for n in notes)
    files = await issue_quote(db_session, quote, settings, pdf=False)  # the automatic issue re-checks the amounts
    assert {f.kind for f in files} == {"docx"}


async def test_ex_vat_nmc_caps_the_ex_vat_total(db_session, settings):
    deal_id = await _seed(db_session, flags=[FLAG_NMC_CAPPED], nmc=D("400000.00"), nmc_with_vat=False)
    quote = await create_quote(db_session, deal_id, settings, today=TODAY)
    assert quote.total_ex_vat <= D("400000.00") and quote.total_ex_vat > D("399000")


async def test_without_the_scoring_flag_the_quote_keeps_list_prices(db_session, settings):
    deal_id = await _seed(db_session, flags=[])
    quote = await create_quote(db_session, deal_id, settings, source="manager", today=TODAY)
    assert quote.total_with_vat == D("496122.15")
    assert not quote.note
    assert not [n for n in await kp_notes(db_session, deal_id) if n.field == "nmc_cap"]


async def test_unknown_nmc_basis_is_not_capped(db_session, settings):
    deal_id = await _seed(db_session, flags=[FLAG_NMC_CAPPED], nmc_with_vat=None)
    with pytest.raises(QuoteError):  # the fit to the НМЦ cannot be verified: no automatic КП
        await create_quote(db_session, deal_id, settings, today=TODAY)
    quote = await create_quote(db_session, deal_id, settings, source="manager", today=TODAY)
    assert quote.total_with_vat == D("496122.15")


async def test_no_representable_price_fits_the_nmc_goes_to_review(db_session, settings):
    """The discount that would fit rounds to 100%: never fall back to the over-budget list prices."""
    deal_id = await _seed(db_session, flags=[FLAG_NMC_CAPPED], nmc=D("1.00"))
    with pytest.raises(QuoteError, match="НМЦ"):
        await create_quote(db_session, deal_id, settings, today=TODAY)
    draft = await create_quote(db_session, deal_id, settings, source="manager", today=TODAY)
    assert "НМЦ" in (draft.note or "")  # the manager sees why it is held


async def test_rounding_below_our_cost_goes_to_review(db_session, settings):
    """The current cost (list 406657.50 ex VAT less a 0.99% discount) is above the capped revenue 402596.31."""
    deal_id = await _seed(db_session, flags=[FLAG_NMC_CAPPED])
    await _discount(db_session, "0.99")
    with pytest.raises(QuoteError, match="себестоимост"):
        await create_quote(db_session, deal_id, settings, today=TODAY)


async def test_an_auto_capped_quote_is_rechecked_against_both_limits_at_issue(db_session, settings):
    deal_id = await _seed(db_session, flags=[FLAG_NMC_CAPPED])
    quote = await create_quote(db_session, deal_id, settings, today=TODAY)
    await _discount(db_session, "0.5")  # the vendor discount fell since: the cost no longer fits
    with pytest.raises(QuoteError, match="себестоимост"):
        await issue_quote(db_session, quote, settings, pdf=False)


async def test_unflagged_auto_build_over_the_nmc_is_capped(db_session, settings):
    """The catalog price rose after scoring (no cap flag): the automatic КП is still priced down to the НМЦ."""
    deal_id = await _seed(db_session, flags=[])
    quote = await create_quote(db_session, deal_id, settings, today=TODAY)
    assert quote.total_with_vat <= NMC
    assert FLAG_NMC_CAPPED in (quote.note or "")
    files = await issue_quote(db_session, quote, settings, pdf=False)
    assert {f.kind for f in files} == {"docx"}


async def test_unflagged_auto_build_with_no_representable_cap_is_refused(db_session, settings):
    deal_id = await _seed(db_session, flags=[], nmc=D("1.00"), cost=None)
    with pytest.raises(QuoteError, match="НМЦ"):
        await create_quote(db_session, deal_id, settings, today=TODAY)


async def test_unflagged_auto_build_below_cost_is_refused(db_session, settings):
    deal_id = await _seed(db_session, flags=[], nmc=D("10000000.00"))
    await _discount(db_session, "1")
    with pytest.raises(QuoteError, match="себестоимост"):  # a 5% price discount against our 1% vendor discount
        await create_quote(db_session, deal_id, settings, discount_pct=D("5"), today=TODAY)


async def test_unflagged_auto_quote_rechecked_at_issue(db_session, settings):
    deal_id = await _seed(db_session, flags=[], nmc=D("10000000.00"))
    quote = await create_quote(db_session, deal_id, settings, today=TODAY)
    lot = await db_session.get(Lot, (await db_session.get(Deal, deal_id)).lot_id)
    lot.nmc = quote.total_with_vat - D("0.01")  # the НМЦ fell since the build
    await db_session.flush()
    with pytest.raises(QuoteError, match="НМЦ"):
        await issue_quote(db_session, quote, settings, pdf=False)


async def test_flagged_but_already_affordable_builds_at_list_price(db_session, settings):
    """The catalog price fell after scoring set the cap flag: no discount needed, the КП is built normally."""
    deal_id = await _seed(db_session, flags=[FLAG_NMC_CAPPED], nmc=D("496122.15"))
    quote = await create_quote(db_session, deal_id, settings, today=TODAY)
    assert quote.total_with_vat == D("496122.15")
    files = await issue_quote(db_session, quote, settings, pdf=False)
    assert {f.kind for f in files} == {"docx"}


async def test_manager_revision_below_cost_needs_a_price_edit(db_session, settings):
    """The capped price is below the current cost: a manager build is not issued until a price is set by hand."""
    deal_id = await _seed(db_session, flags=[FLAG_NMC_CAPPED])
    await _discount(db_session, "0.99")
    draft = await create_quote(db_session, deal_id, settings, source="manager", today=TODAY)
    assert "ниже себестоимости" in (draft.note or "")
    with pytest.raises(QuoteError, match="ниже себестоимости"):
        await issue_quote(db_session, draft, settings, pdf=False)
    edited = await edit_prices(db_session, deal_id, {0: D("536.80")}, settings, base_revision=draft.revision,
                               today=TODAY)
    files = await issue_quote(db_session, edited, settings, pdf=False)
    assert {f.kind for f in files} == {"docx"}
