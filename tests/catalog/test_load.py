import gzip
import json
import os
import subprocess
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select, text

from mprobot.catalog.load import load_catalog, read_jsonl
from mprobot.db.models import CatalogSku

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "catalog"
OFFERS = FIX / "offers.jsonl.gz"
FAMILIES = FIX / "families.jsonl.gz"


def _rows():
    return list(read_jsonl(OFFERS))


def _write(path: Path, rows) -> Path:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return path


async def _by_offer(session, offer_id):
    return (await session.execute(select(CatalogSku).where(CatalogSku.offer_id == offer_id)
                                   .execution_options(populate_existing=True))).scalar_one()


async def test_load_maps_fields_and_derives_term_type_norm(db_session):
    stats = await load_catalog(db_session, [OFFERS], FAMILIES)
    n_offers = len(_rows())
    assert stats.offers == n_offers
    assert stats.inserted == n_offers + stats.on_request_families and stats.updated == 0

    drweb = await _by_offer(db_session, "523302")
    assert drweb.sku == "LBW-BC-12M-67-B3" and drweb.sku_norm == "LBWBC12M67B3"
    assert drweb.price == Decimal("70392.83") and drweb.vat == Decimal("0")
    assert drweb.term_months == 12 and drweb.license_type == "renewal"
    assert drweb.vendor == "Доктор Веб" and drweb.family == "drweb-desktop-security-suite"
    assert drweb.vendor_slug == "drweb" and (drweb.seat_min, drweb.seat_max) == (67, 67)
    assert drweb.active is True and drweb.perpetual is False
    assert drweb.price_includes_vat is True  # Russian retail prices include VAT

    kes = await _by_offer(db_session, "503598")  # KL4210RASDQ, renewal lives in the series title only
    assert kes.license_type == "renewal" and kes.term_months == 24
    assert (kes.min_qty, kes.max_qty) == (150, 249) and kes.vat is None

    csp = await _by_offer(db_session, "410137")  # +0257017
    assert csp.license_type == "new" and csp.term_months is None and csp.perpetual is True

    tls = await _by_offer(db_session, "411895")
    assert tls.license_type == "support" and tls.term_months == 12 and tls.vat == Decimal("0.22")


async def test_families_without_offers_become_on_request_rows(db_session):
    stats = await load_catalog(db_session, [OFFERS], FAMILIES)
    on_req = (await db_session.execute(
        select(CatalogSku).where(CatalogSku.on_request.is_(True)))).scalars().all()
    assert stats.on_request_families == len(on_req) > 0
    row = on_req[0]
    assert row.price is None and row.sku.startswith("ON-REQUEST-") and row.offer_id.startswith("https://")
    assert row.raw["kind"] == "family_on_request" and row.price_includes_vat is None and row.active is True


async def test_reload_is_idempotent_and_missing_offers_turn_inactive(db_session, tmp_path):
    await load_catalog(db_session, [OFFERS], FAMILIES)
    total = (await db_session.execute(select(func.count()).select_from(CatalogSku))).scalar_one()

    again = await load_catalog(db_session, [OFFERS], FAMILIES)
    assert again.inserted == 0 and again.deactivated == 0
    assert (await db_session.execute(select(func.count()).select_from(CatalogSku))).scalar_one() == total

    rows = _rows()
    dropped = next(r for r in rows if r["licence_id"] == 523302)
    changed = dict(next(r for r in rows if r["licence_id"] == 503598), price=1999.5)
    snapshot = [changed if r["licence_id"] == 503598 else r for r in rows if r is not dropped]
    stats = await load_catalog(db_session, [_write(tmp_path / "next.jsonl.gz", snapshot)], FAMILIES, complete=True)
    assert stats.deactivated == 1 and stats.inserted == 0

    gone = await _by_offer(db_session, "523302")
    assert gone.active is False  # kept for matches/quotes history, hidden from search
    assert (await _by_offer(db_session, "503598")).price == Decimal("1999.50")

    back = await load_catalog(db_session, [OFFERS], FAMILIES)
    assert back.inserted == 0
    assert (await _by_offer(db_session, "523302")).active is True


async def test_partial_or_empty_import_never_deactivates(db_session, tmp_path):
    await load_catalog(db_session, [OFFERS], FAMILIES)
    partial = _write(tmp_path / "partial.jsonl.gz", _rows()[:10])
    assert (await load_catalog(db_session, [partial], None)).deactivated == 0
    empty = _write(tmp_path / "empty.jsonl.gz", [])
    assert (await load_catalog(db_session, [empty], None, complete=True)).deactivated == 0
    active = (await db_session.execute(select(func.count()).select_from(CatalogSku)
                                       .where(CatalogSku.active.is_(False)))).scalar_one()
    assert active == 0


async def test_complete_snapshot_deactivates_only_its_own_sources(db_session, tmp_path):
    rows = _rows()
    conf_row = dict(rows[0], licence_id=99999998, sku="CONF-ONLY-1", source="configurator",
                    url="https://store.softline.ru/drweb/conf-only-1-99999998/")
    conf = _write(tmp_path / "conf.jsonl.gz", [conf_row])
    await load_catalog(db_session, [OFFERS, conf], FAMILIES)
    # a complete configurator-only snapshot without that offer: store offers and family rows stay active
    other = _write(tmp_path / "conf2.jsonl.gz", [dict(conf_row, licence_id=99999997, sku="CONF-ONLY-2",
                                                       url="https://store.softline.ru/drweb/conf-only-2-99999997/")])
    stats = await load_catalog(db_session, [other], None, complete=True)
    assert stats.deactivated == 1
    assert (await _by_offer(db_session, "99999998")).active is False
    assert (await _by_offer(db_session, "523302")).active is True


async def test_reload_keeps_vat_basis_even_when_an_offer_turns_on_request(db_session, tmp_path):
    await load_catalog(db_session, [OFFERS], FAMILIES)
    assert (await _by_offer(db_session, "503598")).price_includes_vat is True
    await load_catalog(db_session, [OFFERS], FAMILIES)
    assert (await _by_offer(db_session, "503598")).price_includes_vat is True
    rows = [dict(r, price=None, on_request=True) if r["licence_id"] == 503598 else r for r in _rows()]
    await load_catalog(db_session, [_write(tmp_path / "onreq.jsonl.gz", rows)], FAMILIES)
    row = await _by_offer(db_session, "503598")
    assert row.on_request is True and row.price_includes_vat is True


def test_default_paths_come_from_settings(monkeypatch, tmp_path):
    from mprobot.catalog.load import default_offer_paths
    from mprobot.config import get_settings

    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    monkeypatch.setenv("CATALOG_JSONL", f"{a}{os.pathsep}{b}")
    get_settings.cache_clear()
    try:
        assert default_offer_paths() == [a, b]
    finally:
        get_settings.cache_clear()


async def test_later_file_wins_for_the_same_offer(db_session, tmp_path):
    rows = _rows()
    extra = dict(next(r for r in rows if r["licence_id"] == 523302), price=1.0, source="configurator")
    new = dict(extra, licence_id=99999999, sku="LBW-NEW-1", url="https://store.softline.ru/drweb/x-99999999/")
    conf = _write(tmp_path / "conf.jsonl.gz", [extra, new])
    stats = await load_catalog(db_session, [OFFERS, conf], FAMILIES)
    assert stats.offers == len(rows) + 1
    assert (await _by_offer(db_session, "523302")).price == Decimal("1.00")
    assert (await _by_offer(db_session, "99999999")).sku_norm == "LBWNEW1"


async def test_trgm_index_serves_name(db_session):
    await load_catalog(db_session, [OFFERS], FAMILIES)
    got = (await db_session.execute(text(
        "SELECT sku FROM catalog_skus WHERE name % 'Dr.Web Desktop Security Suite Комплексная защита 67 ПК' "
        "ORDER BY similarity(name, 'Dr.Web Desktop Security Suite Комплексная защита 67 ПК') DESC LIMIT 5"
    ))).scalars().all()
    assert got and all(s.startswith("LBW") for s in got)


def test_cli_rejects_missing_file(tmp_path):
    root = Path(__file__).resolve().parents[2]
    res = subprocess.run(["uv", "run", "python", "-m", "mprobot.catalog.load", str(tmp_path / "nope.jsonl")],
                         cwd=root, capture_output=True, text=True)
    assert res.returncode == 2 and "not found" in res.stderr


async def test_covered_sources_come_from_every_input_row_not_the_deduplicated_ones(db_session, tmp_path):
    rows = _rows()
    await load_catalog(db_session, [OFFERS], FAMILIES)
    first = rows[0]
    store = _write(tmp_path / "store.jsonl.gz", [first])
    conf = _write(tmp_path / "conf.jsonl.gz", [dict(first, source="configurator")])  # wins the dedup
    stats = await load_catalog(db_session, [store, conf], None, complete=True)
    other = next(r for r in rows if r["licence_id"] != first["licence_id"])
    assert stats.deactivated > 0
    assert (await _by_offer(db_session, str(other["licence_id"]))).active is False


async def test_legacy_family_placeholders_are_not_store_rows(db_session):
    await load_catalog(db_session, [OFFERS], FAMILIES)
    await db_session.execute(text("UPDATE catalog_skus SET raw = raw - 'source' "
                                  "WHERE raw->>'kind' = 'family_on_request'"))
    await load_catalog(db_session, [OFFERS], None, complete=True)
    inactive = (await db_session.execute(select(func.count()).select_from(CatalogSku).where(
        CatalogSku.active.is_(False)))).scalar_one()
    assert inactive == 0
