"""Load crawled store offers (`crawl/catalog.jsonl` + `crawl/catalog_configurator.jsonl`) into `catalog_skus`.

Idempotent: upsert by `offer_id` (store licence id, else the offer URL). Offers missing from a new snapshot
are kept (matches and quote lines point at them) but marked `raw.inactive = true` and hidden from search.
Families whose page has no offers at all become one `on_request` row each (offer_id = family URL).

CLI: `uv run python -m mprobot.catalog.load [offers.jsonl ...] [--families families.jsonl]`
(defaults: $CATALOG_JSONL or crawl/catalog.jsonl, plus crawl/catalog_configurator.jsonl when present).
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

from sqlalchemy import func, literal_column, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.catalog.rules import license_type, seat_band, sku_norm, term_info
from mprobot.db.models import CatalogSku

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OFFERS = ROOT / "crawl" / "catalog.jsonl"
DEFAULT_CONFIGURATOR = ROOT / "crawl" / "catalog_configurator.jsonl"
BATCH = 1000

_UPDATABLE = ("licence_id", "sku", "sku_norm", "vendor", "family", "name", "price", "list_price", "currency",
              "vat", "price_includes_vat", "min_qty", "max_qty", "on_request", "term_months", "license_type",
              "url", "raw", "updated_at")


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
    raw.update(snapshot=snapshot, perpetual=term.perpetual, seats=list(seats) if seats else None,
               kind="offer")
    return dict(
        offer_id=offer_id_of(row),
        licence_id=row.get("licence_id"),
        sku=sku,
        sku_norm=sku_norm(sku),
        vendor=row.get("vendor"),
        family=row.get("family_slug"),
        name=full_name,
        price=_dec(row.get("price")),
        list_price=_dec(row.get("list_price")),
        currency=row.get("currency"),
        vat=_dec(row.get("vat")),
        price_includes_vat=None,  # the store page does not say; see lane report
        min_qty=row.get("min_qty"),
        max_qty=row.get("max_qty"),
        on_request=bool(row.get("on_request")) or row.get("price") is None,
        term_months=term.months,
        license_type=license_type(typed_text, default="new"),
        url=row.get("url"),
        raw=raw,
        updated_at=now,
    )


def family_values(fam: dict, snapshot: str, now: datetime) -> dict:
    """A family page with no offers (price on request) -> one placeholder row."""
    title = (fam.get("family_title") or fam["family_slug"]).strip().strip("«»")
    sku = f"ON-REQUEST-{fam['family_slug']}"
    raw = dict(fam, snapshot=snapshot, kind="family_on_request", perpetual=False, seats=None)
    return dict(
        offer_id=fam["url"], licence_id=None, sku=sku, sku_norm=sku_norm(sku), vendor=fam.get("vendor"),
        family=fam["family_slug"], name=title, price=None, list_price=None, currency=None, vat=None,
        price_includes_vat=None, min_qty=None, max_qty=None, on_request=True, term_months=None,
        license_type=license_type(title, default=None), url=fam["url"], raw=raw, updated_at=now,
    )


def collect_values(offer_paths: Iterable[Path], families_path: Path | None, snapshot: str,
                   now: datetime) -> tuple[list[dict], int]:
    by_offer: dict[str, dict] = {}
    offered_families: set[str] = set()
    for path in offer_paths:
        for row in read_jsonl(Path(path)):
            values = offer_values(row, snapshot, now)
            by_offer[values["offer_id"]] = values  # a later file (configurator) wins
            offered_families.add(row.get("family_slug"))
    n_offers = len(by_offer)
    if families_path is not None and Path(families_path).exists():
        for fam in read_jsonl(Path(families_path)):
            if fam.get("on_request") and fam["family_slug"] not in offered_families and fam.get("url"):
                by_offer.setdefault(fam["url"], family_values(fam, snapshot, now))
    return list(by_offer.values()), len(by_offer) - n_offers


async def load_catalog(session: AsyncSession, offer_paths: Iterable[Path], families_path: Path | None = None,
                       *, now: datetime | None = None) -> LoadStats:
    """Upsert one snapshot. Does not commit (the caller owns the transaction)."""
    now = now or datetime.now(UTC)
    snapshot = now.isoformat()
    values, n_fam = collect_values(offer_paths, families_path, snapshot, now)
    stats = LoadStats(offers=len(values) - n_fam, on_request_families=n_fam)
    table = CatalogSku.__table__
    for i in range(0, len(values), BATCH):
        stmt = insert(table).values(values[i:i + BATCH])
        stmt = stmt.on_conflict_do_update(
            index_elements=[table.c.offer_id],
            set_={c: stmt.excluded[c] for c in _UPDATABLE},
        ).returning(literal_column("(xmax = 0)"))
        flags = (await session.execute(stmt)).scalars().all()
        stats.inserted += sum(1 for f in flags if f)
        stats.updated += sum(1 for f in flags if not f)
    deactivate = (
        update(table)
        .where(func.coalesce(table.c.raw["snapshot"].astext, "") != snapshot)
        .where(func.coalesce(table.c.raw["inactive"].astext, "false") != "true")
        .values(raw=table.c.raw.op("||")(func.jsonb_build_object("inactive", True, "inactive_since", snapshot)))
        .returning(table.c.id)
    )
    stats.deactivated = len((await session.execute(deactivate)).scalars().all())
    await session.flush()
    return stats


def default_offer_paths() -> list[Path]:
    env = os.environ.get("CATALOG_JSONL")
    if env:
        return [Path(p) for p in env.split(os.pathsep) if p]
    paths = [DEFAULT_OFFERS]
    if DEFAULT_CONFIGURATOR.exists():
        paths.append(DEFAULT_CONFIGURATOR)
    return paths


async def _main(paths: list[Path], families: Path | None) -> LoadStats:
    from mprobot.config import get_settings
    from mprobot.db.session import make_engine, make_session_factory

    engine = make_engine(get_settings().database_url)
    try:
        async with make_session_factory(engine)() as session:
            stats = await load_catalog(session, paths, families)
            await session.commit()
            return stats
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mprobot.catalog.load", description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="*", type=Path, help="offer jsonl files; later files win per offer")
    ap.add_argument("--families", type=Path, default=None, help="families.jsonl (default: next to the first file)")
    args = ap.parse_args(argv)
    paths = args.paths or default_offer_paths()
    missing = [p for p in paths if not p.exists()]
    if missing:
        print(f"offer file not found: {', '.join(map(str, missing))}", file=sys.stderr)
        return 2
    families = args.families or paths[0].with_name("families.jsonl")
    stats = asyncio.run(_main(paths, families if families.exists() else None))
    print(f"offers={stats.offers} inserted={stats.inserted} updated={stats.updated} "
          f"deactivated={stats.deactivated} on_request_families={stats.on_request_families}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
