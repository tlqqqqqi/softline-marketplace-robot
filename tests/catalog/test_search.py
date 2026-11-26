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
    await catalog.execute(text("UPDATE catalog_skus SET raw = raw || '{\"inactive\": true}' "
                               "WHERE sku = 'LBW-BC-12M-67-B3'"))
    cands = await shortlist(catalog, "Dr.Web LBW-BC-12M-67-B3", 1)
    assert "LBW-BC-12M-67-B3" not in {c.sku for c in cands}
    assert all(not c.on_request for c in await shortlist(catalog, "Яндекс 360", 1, limit=200))
    shown = await shortlist(catalog, "Яндекс 360", 1, limit=200, include_on_request=True)
    assert any(c.on_request and c.price is None for c in shown)
