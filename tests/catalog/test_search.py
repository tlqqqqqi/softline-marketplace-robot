"""Shortlist over a real catalogue subset (all offers of the bench vendors + 500 random others).

Bench items come from `bench/bench.py` SKU_CASES. YA360-ADVANCED-Y is not on any family page; the closest
present offers are the yearly 'Продвинутый + Трекер' (YA360-ADVANCED-TRACK-Y), the per-employee monthly
'Продвинутый' tariff and its top-up.
"""

from pathlib import Path

import pytest

from mprobot.catalog.load import load_catalog
from mprobot.catalog.search import shortlist

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "catalog"

KES_150_2Y = {"KL4210RASDS", "KL4210RASDR", "KL4210RASDE", "KL4210RASDQ", "KL4210RASDW"}

BENCH = [
    ("sku_redos", "ОС РЕД ОС, конфигурация «Рабочая станция», сертифицированная редакция (ФСТЭК), право "
     "использования с технической поддержкой стандартного уровня на 2 года", 15, {"REDOS-DSP-SUP-CER-STD-2YE-0126"}),
    ("sku_pro32", "Продление лицензии антивирус PRO32 Endpoint Security Standart на 1 год на 112 пользователей", 1,
     {"PRO32-PSS-CLS-1Y-112-RN-RU"}),
    ("sku_drweb", "Продление права использования ПО Доктор Веб Desktop Security Suite (Комплексная защита + ЦУ) "
     "на 67 рабочих мест, 12 мес.", 1, {"LBW-BC-12M-67-B3"}),
    ("sku_csp", "Неисключительное право использования СКЗИ КриптоПро CSP 5.0 на одном рабочем месте "
     "(бессрочная лицензия)", 20, {"+0257017"}),
    ("sku_csp_tls", "Сертификат на техническую поддержку (стандартный уровень) СКЗИ КриптоПро CSP на TLS-сервере "
     "до 1000 подключений, срок 1 год", 1, {"STORE-ID-411895"}),
    ("sku_y360", "Предоставление доступа к Яндекс 360 для бизнеса тариф «Продвинутый» на 1 год, 40 учетных записей",
     40, {"YA360-ADVANCED-TRACK-Y", "STORE-ID-534427", "YA360-ADVANCED-ADD"}),
    ("sku_kes_band", "Kaspersky Endpoint Security для бизнеса – Расширенный Plus, электронная лицензия на 24 месяца, "
     "180 узлов", 180, KES_150_2Y),
]


@pytest.fixture
async def catalog(db_session):
    await load_catalog(db_session, [FIX / "offers.jsonl.gz"], FIX / "families.jsonl.gz")
    return db_session


async def test_bench_items_shortlist_holds_the_right_sku(catalog):
    misses = {}
    for case_id, item, qty, ok in BENCH:
        cands = await shortlist(catalog, item, qty)
        skus = [c.sku for c in cands]
        if not ok & set(skus):
            misses[case_id] = skus[:5]
    assert not misses


async def test_bench_items_rank_the_right_sku_in_top_three(catalog):
    for case_id, item, qty, ok in BENCH:
        if case_id == "sku_y360":
            continue  # the yearly SKU is absent; see module doc
        cands = await shortlist(catalog, item, qty)
        assert ok & {c.sku for c in cands[:3]}, (case_id, [c.sku for c in cands[:5]])


async def test_no_match_line_scores_below_every_real_match(catalog):
    cands = await shortlist(catalog, "Лицензия Microsoft Office LTSC Professional Plus 2021, бессрочная", 10)
    assert not any("ltsc" in c.name.lower() for c in cands)
    tops = [(await shortlist(catalog, item, qty))[0].score for _, item, qty, _ in BENCH]
    weakest_real = min(tops)
    assert not cands or cands[0].score < weakest_real


async def test_exact_article_in_text_wins(catalog):
    cands = await shortlist(catalog, "Поставка KL4210RASDQ (продление, академическая), 180 узлов", 180)
    assert cands[0].sku == "KL4210RASDQ" and cands[0].match == "article" and cands[0].score == 1.0
    dashed = await shortlist(catalog, "Dr.Web lbw bc-12m-67-b3", 1)
    assert dashed[0].sku == "LBW-BC-12M-67-B3"


async def test_quantity_band_filters_out_wrong_packages_and_bands(catalog):
    drweb = await shortlist(catalog, "Продление Dr.Web Desktop Security Suite Комплексная защита + ЦУ 1 год, "
                                     "67 ПК", 1)
    assert drweb and all(c.band_ok is not False for c in drweb)
    assert all(c.seats in (None, (67, 67)) for c in drweb)
    kes = await shortlist(catalog, BENCH[-1][1], 180)
    assert all(c.min_qty is None or c.min_qty <= 180 <= c.max_qty for c in kes if c.seats is None)


async def test_vendor_hint_restricts_the_search(catalog):
    cands = await shortlist(catalog, "Endpoint Security продление на 1 год 112 пользователей", 1, vendor_hint="PRO32")
    assert cands and all(c.vendor == "PRO32" for c in cands)
    assert cands[0].sku == "PRO32-PSS-CLS-1Y-112-RN-RU" or cands[0].sku.startswith("PRO32")


async def test_candidate_carries_price_vat_band_for_the_picker(catalog):
    cands = await shortlist(catalog, BENCH[4][1], 1)
    tls = next(c for c in cands if c.sku == "STORE-ID-411895")
    d = tls.as_prompt_dict()
    assert d["offer_id"] == "411895" and d["price"] == "20337.00" and d["vat"] == "0.22"
    assert d["qty_band"] == "1-9999" and d["license_type"] == "support" and d["term_months"] == 12


async def test_inactive_and_on_request_rows_are_hidden(catalog, tmp_path):
    from sqlalchemy import text
    await catalog.execute(text("UPDATE catalog_skus SET active = false WHERE sku = 'LBW-BC-12M-67-B3'"))
    cands = await shortlist(catalog, "Dr.Web LBW-BC-12M-67-B3", 1)
    assert "LBW-BC-12M-67-B3" not in {c.sku for c in cands}
    assert all(not c.on_request for c in await shortlist(catalog, "Яндекс 360", 1, limit=200))
    shown = await shortlist(catalog, "Яндекс 360", 1, limit=200, include_on_request=True)
    assert any(c.on_request and c.price is None for c in shown)


async def _clone(session, src_sku: str, **changes) -> None:
    """Insert a copy of the offer with `src_sku`, under a new offer id, with some columns changed."""
    from sqlalchemy import select

    from mprobot.db.models import CatalogSku
    src = (await session.execute(select(CatalogSku).where(CatalogSku.sku == src_sku).limit(1))).scalar_one()
    cols = {c.name: getattr(src, c.key) for c in CatalogSku.__table__.columns if c.name != "id"}
    cols.update(changes)
    session.add(CatalogSku(**cols))
    await session.flush()


async def test_normalised_key_collision_prefers_the_literal_article(catalog):
    # 'LBW-BC12M-67B3' normalises to the same key as the real 'LBW-BC-12M-67-B3'
    await _clone(catalog, "LBW-BC-12M-67-B3", offer_id="clash-1", licence_id=None, sku="LBW-BC12M-67B3")
    cands = await shortlist(catalog, "Dr.Web LBW-BC-12M-67-B3", 1)
    exact = [c for c in cands if c.match != "trgm"]
    assert [c.sku for c in exact] == ["LBW-BC-12M-67-B3"] and exact[0].score == 1.0


async def test_unresolved_collision_is_flagged_ambiguous(catalog):
    await _clone(catalog, "KL4210RASDQ", offer_id="clash-2", licence_id=None, family="other-family")
    cands = await shortlist(catalog, "Поставка KL4210RASDQ, 180 узлов", 180)
    tied = [c for c in cands if c.sku == "KL4210RASDQ"]
    assert len(tied) == 2 and all(c.match == "exact_ambiguous" and c.score < 1.0 for c in tied)


async def test_collision_resolved_by_vendor_and_band(catalog):
    await _clone(catalog, "KL4210RASDQ", offer_id="clash-3", licence_id=None, vendor_slug="drweb", vendor="X")
    by_vendor = await shortlist(catalog, "Kaspersky KL4210RASDQ, 180 узлов", 180)
    assert [c.offer_id for c in by_vendor if c.match != "trgm"] == ["503598"]
    await _clone(catalog, "KL4210RASDQ", offer_id="clash-4", licence_id=None, min_qty=10, max_qty=14)
    by_band = await shortlist(catalog, "Kaspersky KL4210RASDQ, 180 узлов", 180)
    assert [c.offer_id for c in by_band if c.match != "trgm"] == ["503598"]


async def test_vendor_hint_wildcards_are_literal(catalog):
    from mprobot.catalog.search import _vendor_slugs
    assert await _vendor_slugs(catalog, "что-то", "%") == []
    assert await _vendor_slugs(catalog, "что-то", "_") == []


async def test_nonsense_line_returns_nothing_and_settings_do_not_leak(catalog):
    from sqlalchemy import text
    before = (await catalog.execute(text("SHOW statement_timeout"))).scalar_one()
    assert await shortlist(catalog, "qqqzzz xxyyww", 1) == []
    huge = "Kaspersky Endpoint Security " + "ж" * 100_000
    await shortlist(catalog, huge, 1)  # capped, does not blow up
    assert (await catalog.execute(text("SHOW statement_timeout"))).scalar_one() == before


async def test_requested_interval_filters_the_shortlist(catalog):
    cands = await shortlist(catalog, "Kaspersky Endpoint Security для бизнеса – Расширенный Plus, продление, "
                                     "на 24 месяца, 150-249 узлов", 1)
    banded = [c for c in cands if c.seats is None and c.max_qty is not None]
    assert banded and all(c.min_qty <= 150 and 249 <= c.max_qty for c in banded if c.band_ok)
    assert all(c.band_ok is not False for c in cands)


async def test_shortlist_works_on_a_fresh_backend(engine, database_url):
    # pg_trgm registers its settings only once a trigram function ran in that backend
    from sqlalchemy.ext.asyncio import AsyncSession

    from mprobot.db.session import make_engine
    fresh = make_engine(database_url)
    try:
        async with fresh.connect() as conn:
            session = AsyncSession(bind=conn)
            assert isinstance(await shortlist(session, "Kaspersky Endpoint Security", 1), list)
            await session.close()
    finally:
        await fresh.dispose()


async def _deactivate(session, offer_id: str) -> None:
    from sqlalchemy import text
    await session.execute(text("UPDATE catalog_skus SET active = false WHERE offer_id = :o"), {"o": offer_id})


async def test_exact_match_of_another_vendor_is_dropped_not_restored(catalog):
    await _deactivate(catalog, "503598")
    await _clone(catalog, "KL4210RASDQ", offer_id="clash-5", licence_id=None, vendor_slug="drweb", vendor="X",
                 active=True)
    cands = await shortlist(catalog, "Kaspersky KL4210RASDQ, 180 узлов", 180)
    assert "clash-5" not in {c.offer_id for c in cands}
    assert cands and all(c.match == "trgm" for c in cands)  # fell through to the fuzzy search


async def test_exact_match_outside_the_band_is_not_an_article_hit(catalog):
    await _deactivate(catalog, "503598")
    await _clone(catalog, "KL4210RASDQ", offer_id="clash-6", licence_id=None, min_qty=10, max_qty=14, active=True)
    cands = await shortlist(catalog, "Kaspersky KL4210RASDQ, 180 узлов", 180)
    assert all(c.match == "trgm" for c in cands)


async def test_lone_survivor_of_an_ambiguous_key_is_not_a_certain_hit(catalog):
    await _clone(catalog, "KL4210RASDQ", offer_id="clash-7", licence_id=None, vendor_slug="drweb", vendor="X")
    # written with spaces: not the store's literal article, the key is shared by two offers
    cands = await shortlist(catalog, "Kaspersky KL 4210 RASDQ, 180 узлов", 180)
    exact = [c for c in cands if c.match != "trgm"]
    assert [c.offer_id for c in exact] == ["503598"]
    assert exact[0].match == "exact_ambiguous" and exact[0].score < 1.0


# --- price-on-request families (every on-request family of the store snapshot) ----------------------

PASSWORK_LINE = ("Право использования обновлений программы для электронных вычислительных машин «Менеджер паролей "
                 "Пассворк», редакция до 100 пользователей, расширенные функциональные возможности, гарантия на срок "
                 "2 (два) года")
PT_AF_LINE = ("Поставка лицензий программного обеспечения Web Application Firewall (далее «PT AF Pro») для защиты "
              "веб-приложений, API-шлюзов и сайтов от внешних угроз для ООО \"УК \"ВОЛМА\"")


@pytest.fixture
async def full_catalog(db_session):
    await load_catalog(db_session, [FIX / "offers.jsonl.gz"], FIX / "families_on_request.jsonl.gz")
    return db_session


@pytest.mark.parametrize(("line", "family"), [
    (PASSWORK_LINE, "passvork"),
    (PT_AF_LINE, "pt-application-firewall-pro-pt-af-pro"),
])
async def test_on_request_family_named_in_a_long_line_ranks_in_the_top_three(full_catalog, line, family):
    cands = await shortlist(full_catalog, line, None, include_on_request=True)
    top = [c.family for c in cands[:3]]
    assert family in top, [(c.family, round(c.score, 3)) for c in cands[:5]]
    hit = next(c for c in cands if c.family == family)
    assert hit.on_request and hit.price is None


async def test_priced_offer_wins_a_tie_with_an_on_request_one(catalog):
    # the same offer as an on-request copy: identical name and attributes, so identical scores
    await _clone(catalog, "PRO32-PSS-CLS-1Y-112-RN-RU", offer_id="0-on-request", licence_id=None,
                 sku="PRO32-ON-REQUEST-COPY", price=None, on_request=True)
    cands = await shortlist(catalog, "Продление лицензии антивирус PRO32 Endpoint Security Standart на 1 год на 112 "
                                     "пользователей", 1, include_on_request=True)
    pair = [c for c in cands if c.offer_id in {"0-on-request"} or c.sku == "PRO32-PSS-CLS-1Y-112-RN-RU"]
    assert len(pair) == 2 and pair[0].score == pair[1].score
    assert not pair[0].on_request and pair[1].on_request


async def test_on_request_families_do_not_push_bench_skus_out_of_the_top_three(full_catalog):
    for case_id, item, qty, ok in BENCH:
        if case_id == "sku_y360":
            continue
        cands = await shortlist(full_catalog, item, qty, include_on_request=True)
        assert ok & {c.sku for c in cands[:3]}, (case_id, [(c.sku, round(c.score, 3)) for c in cands[:5]])


KES_5000_LINE = ("ПО Kaspersky Endpoint Security для бизнеса – Стандартный Russian Edition. 5000+ Node 1 year Renewal "
                 "License, KL4863RAYFR")


async def test_family_of_an_absent_article_outside_the_band_outranks_weak_band_fitting_rows(catalog):
    # KL4863RAYFR (5000+ nodes) is not in the store: its family is sold only in bands up to 250-499
    cands = await shortlist(catalog, KES_5000_LINE, 11103, include_on_request=True)
    top = cands[:3]
    assert top and all(c.sku.startswith("KL4863RA") for c in top), [(c.sku, c.band_ok, round(c.score, 3))
                                                                    for c in cands[:6]]
    assert all(c.band_ok is False for c in top)  # flagged: the manager prices the big band by hand


async def test_an_out_of_band_family_row_never_validates_as_a_pass(catalog):
    from types import SimpleNamespace

    from mprobot.catalog.validate import OfferFacts, validate_pick
    cands = await shortlist(catalog, KES_5000_LINE, 11103)
    row = next(c for c in cands if c.sku.startswith("KL4863RA"))
    facts = OfferFacts.from_row(SimpleNamespace(license_type=row.license_type, term_months=row.term_months,
                                                min_qty=row.min_qty, max_qty=row.max_qty, name=row.name,
                                                seats=row.seats, perpetual=row.perpetual, raw={}))
    assert validate_pick(KES_5000_LINE, 11103, facts).verdict != "pass"


async def test_supplemental_named_vendor_rows_do_not_hide_flagged_closest_rows(catalog):
    # every trigram row misses the band; an unbounded named-vendor row must not erase them
    await _clone(catalog, "LBW-BC-12M-67-B3", offer_id="named-1", licence_id=None, sku="NAMED-1", vendor="Зюзюка",
                 vendor_slug="zyuzyuka", name="Зюзюка", min_qty=None, max_qty=None, family="zyuzyuka")
    cands = await shortlist(catalog, "Продление Dr.Web Desktop Security Suite Комплексная защита + ЦУ 1 год, 67 ПК "
                                     "Зюзюка", 1)
    assert any(c.sku == "LBW-BC-12M-67-B3" for c in cands[:3]), [(c.sku, c.band_ok) for c in cands[:5]]


async def test_a_vendor_hint_of_the_named_vendor_keeps_its_family_on_top(full_catalog):
    cands = await shortlist(full_catalog, PASSWORK_LINE, None, vendor_hint="Пассворк", include_on_request=True)
    assert cands and cands[0].family == "passvork"
