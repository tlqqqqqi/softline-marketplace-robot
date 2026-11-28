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
- card enrichment (`supports_card`), outside the page transaction, one request at a time with `card_delay`
  seconds between them: a lot whose LISTING is new or changed (fingerprint in `raw.listing_hash`) gets its
  card read; an unchanged listing's card is re-read when older than 24 h (`raw.card_fetched_at`), at most
  5 per page, least recently attempted first (`raw.card_attempt_at`, set on failures too, so a card that
  keeps failing rotates to the back). `content_hash` is the hash of the enriched material fields, so a
  card-only change re-runs the pipeline; a lot not re-read keeps its stored row (no-op). A card error never
  fails the page: it is kept in `raw.card_error` and in the run's `error_rows`; a new/changed lot is stored
  from the listing, an unchanged one keeps its stored version. A RateLimitError stops card requests for the
  rest of the page.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.core import stages
from mprobot.core.locks import lock_lot_chain
from mprobot.core.models import LotCandidate, content_hash
from mprobot.db.models import Deal, Lot, LotItem, Match, Platform, Quote, Run
from mprobot.sources.base import BaseSource, RateLimitError, SourceDescriptor, SourceError
from mprobot.sources.inactive import INACTIVE_MARK

logger = logging.getLogger(__name__)

MAX_ERROR_ROWS = 100
CARD_DELAY_SECONDS = 1.0
CARD_MAX_AGE = timedelta(hours=24)  # an unchanged listing's card is re-read after this
CARD_REFRESH_PER_PAGE = 5  # at most this many age-based card refreshes per page
LISTING_HASH_KEY = "listing_hash"  # raw: fingerprint of the listing the card was read for
CARD_FETCHED_KEY = "card_fetched_at"  # raw: ISO time of the last successful card read
CARD_ATTEMPT_KEY = "card_attempt_at"  # raw: ISO time of the last card request, failed or not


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
        if (platform.last_error or "").startswith(INACTIVE_MARK):  # was listed inactive, now has a plugin
            platform.enabled = descriptor.enabled_by_default
            platform.last_error = None
            platform.last_error_at = None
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


def _parse_time(value) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _last_attempt(raw: dict) -> datetime:
    return _parse_time(raw.get(CARD_ATTEMPT_KEY) or raw.get(CARD_FETCHED_KEY))


def _card_age_ok(raw: dict | None, now: datetime, max_age: timedelta) -> bool:
    fetched = (raw or {}).get(CARD_FETCHED_KEY)
    try:
        return fetched is not None and now - datetime.fromisoformat(fetched) < max_age
    except (TypeError, ValueError):
        return False


async def enrich_cards(
    session_factory: async_sessionmaker, source: BaseSource, platform: str, lots: list[LotCandidate], *,
    delay: float = CARD_DELAY_SECONDS, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now: datetime | None = None, max_age: timedelta = CARD_MAX_AGE, refresh_budget: int | None = None,
) -> tuple[list[LotCandidate], dict[str, str], list[dict], set[str], dict[str, dict]]:
    """Card pages for one page of listing lots.

    Fetched: a lot whose listing is new or changed (listing fingerprint in raw differs), always; a lot with
    an unchanged listing whose card is missing or older than `max_age`, at most `refresh_budget` per page.
    The stored hash is the hash of the ENRICHED material fields, so a card-only change (items, documents,
    deadline, НМЦ) invalidates the pipeline like a listing change. A lot not fetched keeps its stored hash
    (no-op). Returns (lots, {external_id: hash to store}, errors, ids whose raw must be written even when
    the hash is unchanged, {external_id: raw notes} for unchanged listings whose card was skipped or failed:
    the upsert keeps the LOCKED row as it is then - fields and hash - and only merges these notes into its
    raw, so a refresh read meanwhile by an overlapping collector is never overwritten)."""
    now = now or _now()
    if refresh_budget is None:
        refresh_budget = CARD_REFRESH_PER_PAGE
    lots = list({lot.external_id: lot for lot in lots}.values())  # one card per id (the upsert keeps the last)
    ids = [lot.external_id for lot in lots]
    async with session_factory() as session:
        stored = {r.external_id: r for r in (await session.execute(
            select(Lot.external_id, Lot.content_hash, Lot.raw).where(
                Lot.platform == platform, Lot.external_id.in_(ids))
        )).all()} if ids else {}
    overdue = [
        lot.external_id for lot in lots
        if (row := stored.get(lot.external_id)) is not None
        and (row.raw or {}).get(LISTING_HASH_KEY) == content_hash(lot)
        and not _card_age_ok(row.raw, now, max_age)
    ]
    overdue.sort(key=lambda eid: _last_attempt(stored[eid].raw or {}))  # stable: page order breaks ties
    chosen = set(overdue[:max(refresh_budget, 0)])
    out: list[LotCandidate] = []
    digests: dict[str, str] = {}
    errors: list[dict] = []
    refresh_raw: set[str] = set()
    keep: dict[str, dict] = {}
    fetched = 0
    limited: str | None = None
    for lot in lots:
        listing = content_hash(lot)
        row = stored.get(lot.external_id)
        row_raw = dict(row.raw or {}) if row is not None else {}
        listing_changed = row is None or row_raw.get(LISTING_HASH_KEY) != listing
        if not listing_changed:
            if lot.external_id not in chosen or limited:
                out.append(lot)
                digests[lot.external_id] = row.content_hash  # unchanged: no-op
                keep[lot.external_id] = {}
                continue
        if limited is None:
            if source.card_needed(lot):  # a card read without a request (e.g. another feed) needs no delay
                if fetched:
                    await sleep(delay)
                fetched += 1
            try:
                card = await source.fetch_card(lot)
                if (card.platform, card.external_id) != (lot.platform, lot.external_id):
                    raise ValueError("card returned another lot")
                card = replace(card, raw={**(card.raw or {}), LISTING_HASH_KEY: listing,
                                          CARD_FETCHED_KEY: now.isoformat(), CARD_ATTEMPT_KEY: now.isoformat()})
                out.append(card)
                digests[lot.external_id] = content_hash(card)
                refresh_raw.add(lot.external_id)
                continue
            except RateLimitError as exc:
                error = limited = f"RateLimitError: {exc}"[:300]
            except Exception as exc:  # noqa: BLE001 - a card never fails the page
                error = f"{type(exc).__name__}: {exc}"[:300]
            notes = {"card_error": error, CARD_ATTEMPT_KEY: now.isoformat()}
        else:
            error = limited
            notes = {"card_error": error}  # not requested: the attempt time stays
        logger.warning("card %s/%s: %s", platform, lot.external_id, error)
        errors.append({"external_id": lot.external_id, "error": f"card: {error}"})
        if listing_changed:  # store the listing as is; the card is retried on the refresh cadence
            out.append(replace(lot, raw={**(lot.raw or {}), LISTING_HASH_KEY: listing, **notes}))
            digests[lot.external_id] = listing
            refresh_raw.add(lot.external_id)
        else:  # keep the stored (enriched) version, note the failed refresh
            out.append(lot)
            digests[lot.external_id] = row.content_hash
            keep[lot.external_id] = notes
    return out, digests, errors, refresh_raw, keep


def _keep_manual(old: dict | None, new: dict | None) -> dict:
    """A fresh raw keeps the manager's «вернуть в сделки» override and «убрать в архив» removal
    (`exclusion.RESTORE_KEY`, `exclusion.DISMISS_KEY`)."""
    out = dict(new or {})
    for key in ("manual_restore", "manual_dismiss"):
        if isinstance(old, dict) and key in old:
            out[key] = old[key]
    return out


async def upsert_page(
    session: AsyncSession, platform: str, lots: list[LotCandidate], extractor: str, now: datetime,
    digests: Mapping[str, str] | None = None, refresh_raw: set[str] | frozenset[str] = frozenset(),
    keep: Mapping[str, dict] | None = None,
) -> tuple[int, int]:
    """Upsert one page's lots inside the caller's transaction. Returns (new, changed).
    `digests` overrides the content hash per external_id (card enrichment); `refresh_raw` ids get their raw
    rewritten even when the hash is unchanged (card fetch time, card errors); `keep` ids leave an existing
    locked row as it is (fields, hash) and only merge the given notes into its raw."""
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
        if keep and external_id in keep:
            if keep[external_id]:
                row.raw = {**(row.raw or {}), **keep[external_id]}
            continue
        if row.content_hash == digest:
            if external_id in refresh_raw:
                row.raw = _keep_manual(row.raw, lot.raw)
            continue
        old_raw = row.raw
        for key, value in _lot_fields(lot, digest, extractor, now).items():
            setattr(row, key, value)
        row.raw = _keep_manual(old_raw, row.raw)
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
            batch, digests, refresh_raw, keep = list(lots), None, set(), None
            if source.supports_card:
                batch, digests, card_errors, refresh_raw, keep = await enrich_cards(
                    session_factory, source, descriptor.id, batch, delay=card_delay, sleep=sleep)
                for detail in card_errors:
                    if len(error_rows) < MAX_ERROR_ROWS:
                        error_rows.append({"page": page.page_number, **detail})
            now = _now()
            async with session_factory() as session, session.begin():
                new, changed = await upsert_page(session, descriptor.id, batch, extractor, now, digests,
                                                 refresh_raw, keep)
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
                if stats.status == "ok":
                    values["last_error"] = None  # a clean run clears the previous run's error
                elif stats.error:
                    values.update(last_error=stats.error, last_error_at=finished)
            else:
                values.update(last_error=stats.error, last_error_at=finished)
            await session.execute(update(Platform).where(Platform.name == descriptor.id).values(**values))
    return stats
