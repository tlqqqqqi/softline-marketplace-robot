"""КП priced down to the НМЦ when scoring passed C5 on cost (catalog list price above the НМЦ)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from mprobot.config import Settings
from mprobot.core.score import FLAG_NMC_CAPPED
from mprobot.db.models import CatalogSku, Deal, Lot, LotItem, Match, Platform
from mprobot.kp.quote import create_quote, quote_out
from mprobot.kp.readiness import kp_notes
from mprobot.kp.render import issue_quote

D = Decimal
TODAY = date(2026, 11, 27)
NMC = D("491167.50")  # СберB2B lot 43005583


async def _seed(session, *, flags, nmc=NMC, nmc_with_vat=True) -> int:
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
                                                       "flags": flags}})
    session.add(deal)
    await session.flush()
    return deal.id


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
    quote = await create_quote(db_session, deal_id, settings, today=TODAY)
    assert quote.total_with_vat == D("496122.15")
