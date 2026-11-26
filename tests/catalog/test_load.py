import gzip
import json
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
    assert drweb.raw["vendor_slug"] == "drweb" and drweb.raw["seats"] == [67, 67]

    kes = await _by_offer(db_session, "503598")  # KL4210RASDQ, renewal lives in the series title only
    assert kes.license_type == "renewal" and kes.term_months == 24
    assert (kes.min_qty, kes.max_qty) == (150, 249) and kes.vat is None

    csp = await _by_offer(db_session, "410137")  # +0257017
    assert csp.license_type == "new" and csp.term_months is None and csp.raw["perpetual"] is True

    tls = await _by_offer(db_session, "411895")
    assert tls.license_type == "support" and tls.term_months == 12 and tls.vat == Decimal("0.22")


async def test_families_without_offers_become_on_request_rows(db_session):
    stats = await load_catalog(db_session, [OFFERS], FAMILIES)
    on_req = (await db_session.execute(
        select(CatalogSku).where(CatalogSku.on_request.is_(True)))).scalars().all()
    assert stats.on_request_families == len(on_req) > 0
    row = on_req[0]
    assert row.price is None and row.sku.startswith("ON-REQUEST-") and row.offer_id.startswith("https://")
    assert row.raw["kind"] == "family_on_request"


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
    stats = await load_catalog(db_session, [_write(tmp_path / "next.jsonl.gz", snapshot)], FAMILIES)
    assert stats.deactivated == 1 and stats.inserted == 0

    gone = await _by_offer(db_session, "523302")
    assert gone.raw.get("inactive") is True  # kept for matches/quotes history, hidden from search
    assert (await _by_offer(db_session, "503598")).price == Decimal("1999.50")

    back = await load_catalog(db_session, [OFFERS], FAMILIES)
    assert back.inserted == 0
    assert (await _by_offer(db_session, "523302")).raw.get("inactive") is None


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
