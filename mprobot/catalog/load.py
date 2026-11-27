"""Load crawled store offers (`crawl/catalog.jsonl` + `crawl/catalog_configurator.jsonl`) into `catalog_skus`.

Idempotent: upsert by `offer_id` (store licence id, else the offer URL); every loaded row becomes `active`.
Deactivation happens only for an explicitly complete snapshot (`complete=True` / `--complete`) and only among
rows of the sources the given files cover (`raw.source`: 'store' for catalog.jsonl, 'configurator', 'families'
for on-request family rows). Such missing rows are kept (matches and quote lines point at them) with
`active = false`, hidden from search. A partial or empty import never deactivates anything.
Families whose page has no offers at all become one `on_request` row each (offer_id = family URL).
Priced store offers carry `price_includes_vat = True` (Russian retail prices include VAT; integrator decision).

CLI: `uv run python -m mprobot.catalog.load [offers.jsonl ...] [--families families.jsonl] [--complete]`
(defaults: Settings.catalog_jsonl (CATALOG_JSONL, os.pathsep list), plus crawl/catalog_configurator.jsonl
when present and the setting is left at its default).
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import os
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import case, func, literal_column, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.catalog.rules import license_type, seat_band, sku_norm, term_info
from mprobot.db.models import CatalogSku

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OFFERS = ROOT / "crawl" / "catalog.jsonl"
DEFAULT_CONFIGURATOR = ROOT / "crawl" / "catalog_configurator.jsonl"
BATCH = 1000

_UPDATABLE = ("licence_id", "sku", "sku_norm", "vendor", "vendor_slug", "family", "name", "price", "list_price",
              "currency", "vat", "min_qty", "max_qty", "on_request", "term_months", "license_type", "perpetual",
              "seat_min", "seat_max", "active", "url", "raw", "updated_at")
STORE_SOURCE = "store"  # catalog.jsonl rows carry no `source`
FAMILY_SOURCE = "families"


@dataclass
class LoadStats:
    offers: int = 0
    inserted: int = 0
    updated: int = 0
    deactivated: int = 0
    on_request_families: int = 0


def read_jsonl(path: Path) -> Iterator[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def _dec(value) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def offer_id_of(row: dict) -> str:
    lid = row.get("licence_id")
    if lid not in (None, ""):
        return str(lid)
    if not row.get("url"):
        raise ValueError(f"offer without licence_id and url: {row.get('sku')!r}")
    return row["url"]


def offer_values(row: dict, snapshot: str, now: datetime) -> dict:
    """One crawled offer -> catalog_skus column values."""
    full_name = (row.get("full_name") or row.get("name") or "").strip()
    typed_text = f"{row.get('series') or ''} {full_name}"
    term = term_info(full_name)
    if term.months is None and not term.perpetual:
        term = term_info(typed_text)
    seats = seat_band(full_name)
    sku = (row.get("sku") or "").strip()
    raw = {k: v for k, v in row.items() if k not in ("full_name",)}
    source = row.get("source") or STORE_SOURCE
    raw.update(snapshot=snapshot, perpetual=term.perpetual, seats=list(seats) if seats else None,
               kind="offer", source=source)
    price = _dec(row.get("price"))
    return dict(
        offer_id=offer_id_of(row),
        licence_id=row.get("licence_id"),
        sku=sku,
        sku_norm=sku_norm(sku),
        vendor=row.get("vendor"),
        vendor_slug=row.get("vendor_slug"),
        family=row.get("family_slug"),
        name=full_name,
        price=price,
        list_price=_dec(row.get("list_price")),
        currency=row.get("currency"),
        vat=_dec(row.get("vat")),
        price_includes_vat=True if price is not None else None,  # Russian retail prices include VAT
        min_qty=row.get("min_qty"),
        max_qty=row.get("max_qty"),
        on_request=bool(row.get("on_request")) or row.get("price") is None,
        term_months=term.months,
        license_type=license_type(typed_text, default="new"),
        perpetual=term.perpetual,
        seat_min=seats[0] if seats else None,
        seat_max=seats[1] if seats else None,
        active=True,
        url=row.get("url"),
        raw=raw,
        updated_at=now,
    )


ON_REQUEST_SKU_PREFIX = "ON-REQUEST-"  # placeholder article of a price-on-request family (not printed in a КП)


def family_values(fam: dict, snapshot: str, now: datetime) -> dict:
    """A family page with no offers (price on request) -> one placeholder row."""
    title = (fam.get("family_title") or fam["family_slug"]).strip().strip("«»")
    sku = f"{ON_REQUEST_SKU_PREFIX}{fam['family_slug']}"
    raw = dict(fam, snapshot=snapshot, kind="family_on_request", perpetual=False, seats=None, source=FAMILY_SOURCE)
    return dict(
        offer_id=fam["url"], licence_id=None, sku=sku, sku_norm=sku_norm(sku), vendor=fam.get("vendor"),
        vendor_slug=fam.get("vendor_slug"), family=fam["family_slug"], name=title, price=None, list_price=None,
        currency=None, vat=None, price_includes_vat=None, min_qty=None, max_qty=None, on_request=True,
        term_months=None, license_type=license_type(title, default=None), perpetual=None, seat_min=None,
        seat_max=None, active=True, url=fam["url"], raw=raw, updated_at=now,
    )


def collect_values(offer_paths: Iterable[Path], families_path: Path | None, snapshot: str,
                   now: datetime, sources: set[str] | None = None) -> tuple[list[dict], int]:
    """Deduplicated column values and the number of family placeholders. `sources` (when given) receives
    every source the input rows name, taken before deduplication drops a row."""
    by_offer: dict[str, dict] = {}
    offered_families: set[str] = set()
    sources = sources if sources is not None else set()
    for path in offer_paths:
        for row in read_jsonl(Path(path)):
            values = offer_values(row, snapshot, now)
            sources.add(values["raw"]["source"])
            by_offer[values["offer_id"]] = values  # a later file (configurator) wins
            offered_families.add(row.get("family_slug"))
    n_offers = len(by_offer)
    if families_path is not None and Path(families_path).exists():
        for fam in read_jsonl(Path(families_path)):
            if fam.get("on_request") and fam["family_slug"] not in offered_families and fam.get("url"):
                by_offer.setdefault(fam["url"], family_values(fam, snapshot, now))
                sources.add(FAMILY_SOURCE)
    return list(by_offer.values()), len(by_offer) - n_offers


async def load_catalog(session: AsyncSession, offer_paths: Iterable[Path], families_path: Path | None = None,
                       *, complete: bool = False, now: datetime | None = None) -> LoadStats:
    """Upsert one snapshot. Does not commit (the caller owns the transaction).

    `complete=True` declares the files a full snapshot of the sources they contain: active rows of those
    sources that the snapshot lacks become inactive. Without it nothing is deactivated.
    """
    now = now or datetime.now(UTC)
    snapshot = now.isoformat()
    covered: set[str] = set()
    values, n_fam = collect_values(offer_paths, families_path, snapshot, now, covered)
    stats = LoadStats(offers=len(values) - n_fam, on_request_families=n_fam)
    table = CatalogSku.__table__
    for i in range(0, len(values), BATCH):
        stmt = insert(table).values(values[i:i + BATCH])
        set_ = {c: stmt.excluded[c] for c in _UPDATABLE}
        # a reload never resets a known VAT basis to NULL (e.g. an offer that turned on-request)
        set_["price_includes_vat"] = func.coalesce(stmt.excluded.price_includes_vat, table.c.price_includes_vat)
        stmt = stmt.on_conflict_do_update(index_elements=[table.c.offer_id], set_=set_)
        stmt = stmt.returning(literal_column("(xmax = 0)"))
        flags = (await session.execute(stmt)).scalars().all()
        stats.inserted += sum(1 for f in flags if f)
        stats.updated += sum(1 for f in flags if not f)
    sources = sorted(covered)
    if complete and sources:
        # rows written before `raw.source` existed: family placeholders by their kind, the rest are store rows
        legacy = case((table.c.raw["kind"].astext == "family_on_request", FAMILY_SOURCE), else_=STORE_SOURCE)
        deactivate = (
            update(table)
            .where(table.c.active.is_(True))
            .where(func.coalesce(table.c.raw["source"].astext, legacy).in_(sources))
            .where(func.coalesce(table.c.raw["snapshot"].astext, "") != snapshot)
            .values(active=False, raw=table.c.raw.op("||")(func.jsonb_build_object("inactive_since", snapshot)))
            .returning(table.c.id)
        )
        stats.deactivated = len((await session.execute(deactivate)).scalars().all())
    await session.flush()
    return stats


def default_offer_paths() -> list[Path]:
    from mprobot.config import Settings, get_settings

    setting = get_settings().catalog_jsonl
    paths = [Path(p) for p in setting.split(os.pathsep) if p]
    if setting == Settings.model_fields["catalog_jsonl"].default and DEFAULT_CONFIGURATOR.exists():
        paths.append(DEFAULT_CONFIGURATOR)
    return paths


async def _main(paths: list[Path], families: Path | None, complete: bool) -> LoadStats:
    from mprobot.config import get_settings
    from mprobot.db.session import make_engine, make_session_factory

    engine = make_engine(get_settings().database_url)
    try:
        async with make_session_factory(engine)() as session:
            stats = await load_catalog(session, paths, families, complete=complete)
            await session.commit()
            return stats
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mprobot.catalog.load", description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="*", type=Path, help="offer jsonl files; later files win per offer")
    ap.add_argument("--families", type=Path, default=None, help="families.jsonl (default: next to the first file)")
    ap.add_argument("--complete", action="store_true",
                    help="the files are a full snapshot of their sources: deactivate offers they lack")
    args = ap.parse_args(argv)
    paths = args.paths or default_offer_paths()
    missing = [p for p in paths if not p.exists()]
    if missing:
        print(f"offer file not found: {', '.join(map(str, missing))}", file=sys.stderr)
        return 2
    families = args.families or paths[0].with_name("families.jsonl")
    stats = asyncio.run(_main(paths, families if families.exists() else None, args.complete))
    print(f"offers={stats.offers} inserted={stats.inserted} updated={stats.updated} "
          f"deactivated={stats.deactivated} on_request_families={stats.on_request_families}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
