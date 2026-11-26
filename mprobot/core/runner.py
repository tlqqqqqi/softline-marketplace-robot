"""`collect` for one platform: iter_pages -> parse -> upsert lots + lot_items, one transaction per page.

- identity is (platform, external_id); a page's duplicate ids collapse to the last occurrence;
- `content_hash` over the material fields decides: same hash -> no-op (only `last_seen_at` moves),
  new hash -> fields and items rewritten, stage reset to `collected`, hard checks cleared, the
  current КП marked stale (quotes draft/issued -> stale, deals.kp_status ready/pending -> stale);
- the page's `next_cursor` is written to `platforms.cursor` in the SAME transaction as its lots, so
  a crash never advances the cursor past uncommitted lots;
- a typed source error stops the run: status `partial` when some page committed, else `failed`;
  row parse errors below the drift threshold also make the run `partial`, and the failed rows are
  kept in `runs.error_rows` (capped) so nothing is lost silently;
- items are rewritten by position; a match on an item whose content changed (or moved) is deleted
  in the same transaction, so a match never points at a different item;
- one `runs` row per run (found, new, changed, errors, duration);
- card enrichment (`supports_card`): `fetch_card` is called only for lots whose LISTING is new or changed
  (or whose last card attempt failed), outside the page transaction, one request at a time with
  `card_delay` seconds between them. The stored `content_hash` stays the hash of the listing, so an
  unchanged listing is a no-op even though the stored fields come from the card. A card error never fails
  the page: the listing lot is stored with `raw.card_error`, the run's `error_rows` name the lot, and its
  hash is the listing hash marked "no card", so the next run retries the card without resetting the
  pipeline; a RateLimitError stops card requests for the rest of the page.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.core import stages
from mprobot.core.locks import lock_lot_chain
from mprobot.core.models import LotCandidate, content_hash
from mprobot.db.models import Deal, Lot, LotItem, Match, Platform, Quote, Run
from mprobot.sources.base import BaseSource, RateLimitError, SourceDescriptor, SourceError

logger = logging.getLogger(__name__)

MAX_ERROR_ROWS = 100
CARD_DELAY_SECONDS = 1.0


@dataclass
class RunStats:
    run_id: int
    status: str = "running"
    pages: int = 0
    found: int = 0
    new: int = 0
    changed: int = 0
    errors: int = 0
    error: str | None = None
    error_rows: list | None = None


def _now() -> datetime:
    return datetime.now(UTC)


async def ensure_platform(session: AsyncSession, descriptor: SourceDescriptor) -> Platform:
    """The platform row for a descriptor; created on first sight (enabled from the descriptor)."""
    platform = (await session.execute(select(Platform).where(Platform.name == descriptor.id))).scalar_one_or_none()
    if platform is None:
        platform = Platform(
            name=descriptor.id,
            title=descriptor.title,
            transport=descriptor.transport,
            enabled=descriptor.enabled_by_default,
            cursor={},
        )
        session.add(platform)
        await session.flush()
    else:
        platform.title = descriptor.title
        platform.transport = descriptor.transport
    return platform


def _evidence_json(lot: LotCandidate, extractor: str, now: datetime) -> dict:
    out = {}
    for name, ev in lot.evidence.items():
        data = ev.to_json()
        data["url"] = data["url"] or lot.url
        data["captured_at"] = data["captured_at"] or now.isoformat()
        data["extractor"] = extractor
        out[name] = data
    return out


def _lot_fields(lot: LotCandidate, digest: str, extractor: str, now: datetime) -> dict:
    return dict(
        url=lot.url,
        title=lot.title,
        customer_name=lot.customer_name,
        customer_inn=lot.customer_inn,
        region=lot.region,
        nmc=lot.nmc,
        nmc_with_vat=lot.nmc_with_vat,
        currency=lot.currency,
        published_at=lot.published_at,
        kp_deadline=lot.kp_deadline,
        procedure_type=lot.procedure_type,
        msp_only=lot.msp_only,
        payment_text=lot.payment_text,
        contract_text=lot.contract_text,
        requirements_text=lot.requirements_text,
        delivery_text=lot.delivery_text,
        kp_validity_text=lot.kp_validity_text,
        docs=[{"name": d.name, "url": d.url, "size_hint": d.size_hint} for d in lot.docs],
        raw=lot.raw,
        evidence=_evidence_json(lot, extractor, now),
        content_hash=digest,
    )


async def _write_items(session: AsyncSession, lot_id: int, lot: LotCandidate) -> None:
    """Rewrite items by position, drop the withdrawn tail. An item whose content changed at its
    position loses its match (same transaction); an unchanged item keeps it."""
    existing = {
        item.position: item
        for item in (await session.execute(select(LotItem).where(LotItem.lot_id == lot_id))).scalars()
    }
    stale_match_items: list[int] = []
    for position, item in enumerate(lot.items):
        row = existing.pop(position, None)
        new_values = (item.name, item.qty, item.unit, item.unit_price, item.okpd2)
        if row is None:
            row = LotItem(lot_id=lot_id, position=position)
            session.add(row)
        elif (row.name, row.qty, row.unit, row.unit_price, row.okpd2) != new_values:
            stale_match_items.append(row.id)
        row.name, row.qty, row.unit, row.unit_price, row.okpd2 = new_values
    if stale_match_items:
        await session.execute(delete(Match).where(Match.lot_item_id.in_(stale_match_items)))
    if existing:
        await session.execute(delete(LotItem).where(LotItem.id.in_([r.id for r in existing.values()])))


async def mark_kp_stale(session: AsyncSession, lot_id: int) -> None:
    # the shared lock order Lot -> Deal -> Quote (as quote revision writers and КП issue take it)
    await lock_lot_chain(session, lot_id=lot_id)
    deal_ids = select(Deal.id).where(Deal.lot_id == lot_id).scalar_subquery()
    await session.execute(
        update(Quote).where(Quote.deal_id.in_(deal_ids), Quote.status.in_(("draft", "issued"))).values(status="stale")
    )
    await session.execute(
        update(Deal)
        .where(Deal.lot_id == lot_id, Deal.kp_status.in_(("ready", "pending")))
        .values(kp_status="stale", updated_at=_now())
    )


def no_card_hash(listing_hash: str) -> str:
    """The stored hash of a lot whose card could not be read: differs from the listing hash (retry next run)
    and is stable while the listing stays the same (no pipeline reset while the card keeps failing)."""
    return hashlib.sha256(f"{listing_hash}:no-card".encode()).hexdigest()


async def enrich_cards(
    session_factory: async_sessionmaker, source: BaseSource, platform: str, lots: list[LotCandidate], *,
    delay: float = CARD_DELAY_SECONDS, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[list[LotCandidate], dict[str, str], list[dict]]:
    """Card pages for the new/changed lots of one page. Returns (lots, {external_id: hash to store}, errors)."""
    ids = [lot.external_id for lot in lots]
    async with session_factory() as session:
        stored = dict((await session.execute(
            select(Lot.external_id, Lot.content_hash).where(Lot.platform == platform, Lot.external_id.in_(ids))
        )).all()) if ids else {}
    out: list[LotCandidate] = []
    digests: dict[str, str] = {}
    errors: list[dict] = []
    fetched = 0
    limited: str | None = None
    for lot in lots:
        listing = content_hash(lot)
        digests[lot.external_id] = listing
        if stored.get(lot.external_id) == listing:
            out.append(lot)
            continue
        error = limited
        if error is None:
            if fetched:
                await sleep(delay)
            fetched += 1
            try:
                card = await source.fetch_card(lot)
                if (card.platform, card.external_id) != (lot.platform, lot.external_id):
                    raise ValueError("card returned another lot")
                out.append(card)
                continue
            except RateLimitError as exc:
                error = limited = f"RateLimitError: {exc}"[:300]
            except Exception as exc:  # noqa: BLE001 - a card never fails the page
                error = f"{type(exc).__name__}: {exc}"[:300]
        logger.warning("card %s/%s: %s", platform, lot.external_id, error)
        errors.append({"external_id": lot.external_id, "error": f"card: {error}"})
        out.append(replace(lot, raw={**(lot.raw or {}), "card_error": error}))
        digests[lot.external_id] = no_card_hash(listing)
    return out, digests, errors


async def upsert_page(
    session: AsyncSession, platform: str, lots: list[LotCandidate], extractor: str, now: datetime,
    digests: Mapping[str, str] | None = None,
) -> tuple[int, int]:
    """Upsert one page's lots inside the caller's transaction. Returns (new, changed).
    `digests` overrides the content hash per external_id (card-enriched lots keep their listing hash)."""
    by_id: dict[str, LotCandidate] = {}
    for lot in lots:
        if lot.platform != platform:
            raise ValueError(f"lot {lot.external_id!r} claims platform {lot.platform!r}, run is {platform!r}")
        by_id[lot.external_id] = lot
    if not by_id:
        return 0, 0
    existing = {
        row.external_id: row
        for row in (
            await session.execute(
                select(Lot).where(Lot.platform == platform, Lot.external_id.in_(list(by_id)))
                # NO KEY UPDATE: does not block FK inserts (llm_calls, analyses) from other transactions
                .with_for_update(key_share=True)
            )
        ).scalars()
    }
    new = changed = 0
    for external_id, lot in by_id.items():
        digest = (digests or {}).get(external_id) or content_hash(lot)
        row = existing.get(external_id)
        if row is None:
            row = Lot(platform=platform, external_id=external_id, stage=stages.COLLECTED,
                      first_seen_at=now, last_seen_at=now, stage_updated_at=now,
                      **_lot_fields(lot, digest, extractor, now))
            session.add(row)
            await session.flush()
            await _write_items(session, row.id, lot)
            new += 1
            continue
        row.last_seen_at = now
        if row.content_hash == digest:
            continue
        for key, value in _lot_fields(lot, digest, extractor, now).items():
            setattr(row, key, value)
        row.stage = stages.COLLECTED
        row.stage_updated_at = now
        row.stage_error = None
        row.stage_attempts = 0
        row.hard_checks = {}
        row.excluded_reason = None
        row.changed_at = now
        await _write_items(session, row.id, lot)
        await mark_kp_stale(session, row.id)
        changed += 1
    return new, changed


async def record_failed_run(
    session_factory: async_sessionmaker, descriptor: SourceDescriptor, error: str
) -> RunStats:
    """A run that could not start (e.g. TransportConfigError): one `failed` runs row, platform error set."""
    now = _now()
    async with session_factory() as session, session.begin():
        await ensure_platform(session, descriptor)
        run = Run(platform=descriptor.id, status="failed", started_at=now, finished_at=now,
                  errors=1, error=error, duration_ms=0)
        session.add(run)
        await session.execute(update(Platform).where(Platform.name == descriptor.id).values(
            last_run_at=now, last_error=error, last_error_at=now))
        await session.flush()
        return RunStats(run_id=run.id, status="failed", errors=1, error=error)


async def collect_platform(
    session_factory: async_sessionmaker, source: BaseSource, descriptor: SourceDescriptor, *,
    card_delay: float = CARD_DELAY_SECONDS, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> RunStats:
    """One collect run of one platform. Never raises a SourceError: it is recorded on the run."""
    if source.name != descriptor.id:
        raise ValueError(f"source {source.name!r} does not match descriptor {descriptor.id!r}")
    started = time.monotonic()
    async with session_factory() as session, session.begin():
        platform = await ensure_platform(session, descriptor)
        cursor = dict(platform.cursor or {})
        run = Run(platform=descriptor.id, status="running", started_at=_now())
        session.add(run)
        await session.flush()
        stats = RunStats(run_id=run.id)

    extractor = f"{descriptor.id}@v{source.parser_version}"
    failure: BaseException | None = None
    error_rows: list[dict] = []
    try:
        async for page in source.iter_pages(cursor):
            lots = source.parse(page)
            batch, digests = list(lots), None
            if source.supports_card:
                batch, digests, card_errors = await enrich_cards(
                    session_factory, source, descriptor.id, batch, delay=card_delay, sleep=sleep)
                for detail in card_errors:
                    if len(error_rows) < MAX_ERROR_ROWS:
                        error_rows.append({"page": page.page_number, **detail})
            now = _now()
            async with session_factory() as session, session.begin():
                new, changed = await upsert_page(session, descriptor.id, batch, extractor, now, digests)
                if page.next_cursor is not None:
                    await session.execute(
                        update(Platform).where(Platform.name == descriptor.id).values(cursor=page.next_cursor)
                    )
            stats.pages += 1
            stats.found += len(lots)
            stats.new += new
            stats.changed += changed
            stats.errors += getattr(lots, "errors", 0)
            for detail in getattr(lots, "error_details", []):
                if len(error_rows) < MAX_ERROR_ROWS:
                    error_rows.append({"page": page.page_number, "error": detail})
    except SourceError as exc:
        failure = exc
        stats.errors += 1
        stats.error = f"{type(exc).__name__}: {exc}"
        logger.warning("collect %s: %s", descriptor.id, stats.error)
    except BaseException as exc:
        failure = exc
        stats.errors += 1
        stats.error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if failure is not None:
            stats.status = "partial" if stats.pages else "failed"
        else:
            stats.status = "partial" if stats.errors else "ok"
        stats.error_rows = error_rows
        finished = _now()
        async with session_factory() as session, session.begin():
            await session.execute(
                update(Run).where(Run.id == stats.run_id).values(
                    status=stats.status, finished_at=finished, pages=stats.pages, found=stats.found,
                    new=stats.new, changed=stats.changed, errors=stats.errors, error=stats.error,
                    error_rows=error_rows,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            )
            values: dict = {"last_run_at": finished}
            if failure is None:
                values["last_ok_at"] = finished
            else:
                values.update(last_error=stats.error, last_error_at=finished)
            await session.execute(update(Platform).where(Platform.name == descriptor.id).values(**values))
    return stats
