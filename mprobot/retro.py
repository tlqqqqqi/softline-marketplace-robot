"""Retro ingest: run the whole pipeline on past lots, judged as of their publication.

    python -m mprobot.retro sberb2b 43005583 [more numbers or uuids ...] [--hours-after 1] [--reference]
    python -m mprobot.retro mark <lot id> [...]      # put a retro lot in the public showcase
    python -m mprobot.retro unmark <lot id> [...]    # take it out

`--reference` (or `mark`) sets `raw.reference = true`: the lot is shown in the public, read-only showcase
«Идеальные заявки» (`/api/public/...`). Only retro lots are marked; a rerun without the flag keeps the mark.

For each need: read the СберB2B card by number or uuid (utp_sbast plugin, RU transport), upsert it as a lot of
platform `utp_sbast` with `raw.feed = "sberb2b"` and `raw.retro = true`, then run the worker's own stage
handlers prefilter -> classify -> read_docs -> hard filters + match -> score -> КП with the clock set to the lot's
publication time + `--hours-after` (H5 and C4 are judged as a real-time run would have judged them), and print
the deal: met x/5, every check with its state, the КП status or why there is none.

Honesty: the rule clock is moved and stored in raw.retro_clock; the КП deadline of a retro lot is judged at that
clock too (`kp.render.kp_clock`), so the whole chain up to the КП files runs as it would have then. Only a 5/5 deal
gets an automatic КП. Retro lots are marked «ретро» everywhere and never mailed (their real deadline has passed).
Isolation: a need that is already a LIVE lot (same platform + external id, not retro) is refused unless `--force`.
A new need is first committed as a lot parked in `review` (the worker runs no step on it) by an insert-only claim
(ON CONFLICT DO NOTHING: a lot the collector inserts at the same moment wins and is then checked, locked, as an
existing one); an existing one is not touched before the replay, and the live condition is checked again under the
replay's lot lock. The card upsert, a fresh match of every item (older matches are deleted: a replay
re-decides them) and every step then run in ONE transaction that holds the lot row lock (the worker's SKIP LOCKED
passes it by); a failure rolls the whole run back, the existing lot, deal and quotes stay as they were, and the
error is printed. Retro deals carry `retro: true` in the API (badge «ретро» in the web app) and, with their
deadline passed, never reach the daily mail or Telegram.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.core.models import LotCandidate, content_hash
from mprobot.core.runner import _lot_fields, _write_items, ensure_platform, upsert_page
from mprobot.core.score import CRITERIA_CODES, HARD_CODES
from mprobot.core.stage_llm import classify_stage, match_stage, read_docs_stage
from mprobot.core.stage_rules import hardfilter_stage, prefilter_stage, score_stage
from mprobot.db.models import Deal, Lot, LotItem, Match, Quote
from mprobot.kp import stage as kp_stage
from mprobot.sources.platforms._shared import MSK
from mprobot.sources.platforms.utp_sbast import DESCRIPTOR, UtpSbastSource

log = logging.getLogger("mprobot.retro")
FEEDS = ("sberb2b",)
PARKED = stages.REVIEW  # no worker step reads it


def retro_clock(published_at: datetime, hours_after: float) -> datetime:
    return published_at.astimezone(UTC) + timedelta(hours=hours_after)


@dataclass
class RetroResult:
    ident: str
    lot_id: int | None = None
    external_id: str | None = None
    title: str | None = None
    url: str | None = None
    clock: datetime | None = None
    stage: str | None = None
    excluded_reason: str | None = None
    met: int | None = None
    review_required: bool | None = None
    reason: str | None = None
    hard: dict = field(default_factory=dict)  # code -> (state, why)
    criteria: dict = field(default_factory=dict)  # code -> (state, why, evidence source)
    kp: str = ""
    error: str | None = None
    reference: bool = False  # in the public showcase «Идеальные заявки»


class RetroCollision(RuntimeError):
    """The need is already a live (not retro) lot: a replay would overwrite it."""


def _refuse_live(row: Lot, platform: str, external_id: str, force: bool) -> None:
    if (row.raw or {}).get("retro") is not True and not force:
        raise RetroCollision(
            f"закупка {platform}/{external_id} уже есть как живой лот (id {row.id}, не ретро): "
            "ретро-прогон перезаписал бы её; повторите с --force, если это и нужно")


async def _claim(sf: async_sessionmaker, source: UtpSbastSource, lot: LotCandidate, force: bool) -> int:
    """Insert-only claim of the need, committed (llm_calls and analyses written on their own connections need the
    row). A NEW lot goes in parked in `review` with `raw.retro = true` (INSERT ... ON CONFLICT DO NOTHING); when the
    row already exists - or a collector commits it concurrently, the insert then waits for it and does nothing - the
    existing row is locked and is never touched here: a live (not retro) lot is refused unless `force`, and
    `_pipeline` upserts the card in its own transaction, so a failed replay leaves it as it was."""
    now = datetime.now(UTC)
    extractor = f"{DESCRIPTOR.id}@v{source.parser_version}"
    async with sf() as session, session.begin():
        await ensure_platform(session, DESCRIPTOR)
        fields = _lot_fields(lot, content_hash(lot), extractor, now)
        fields["raw"] = {**(lot.raw or {}), "retro": True}
        new_id = await session.scalar(
            insert(Lot).values(platform=source.name, external_id=lot.external_id, stage=PARKED, first_seen_at=now,
                               last_seen_at=now, stage_updated_at=now, **fields)
            .on_conflict_do_nothing(index_elements=[Lot.platform, Lot.external_id]).returning(Lot.id))
        if new_id is not None:
            await _write_items(session, new_id, lot)
            return new_id
        row = (await session.execute(select(Lot).where(
            Lot.platform == source.name, Lot.external_id == lot.external_id).with_for_update(key_share=True)
        )).scalar_one()
        _refuse_live(row, source.name, lot.external_id, force)
        return row.id


async def _prepare(sf: async_sessionmaker, source: UtpSbastSource, ident: str, force: bool) -> tuple[int, LotCandidate]:
    lot = await source.fetch_need(ident, retro=True)
    return await _claim(sf, source, lot, force), lot


async def _pipeline(sf: async_sessionmaker, settings: Settings, lot_id: int, hours_after: float,
                    card: LotCandidate | None = None, source: UtpSbastSource | None = None, reference: bool = False,
                    force: bool = False, **seams) -> datetime:
    """The card upsert and all steps in ONE transaction under the lot lock; returns the rule clock used.
    The live-lot condition is checked again on the locked row (a live lot is never replayed without `force`).
    Any failure rolls everything back: the lot, its items, matches, deal and quotes stay as they were."""
    llm = {"chain_factory": seams.get("chain_factory")}
    async with sf() as session, session.begin():
        lot = (await session.execute(
            select(Lot).where(Lot.id == lot_id).with_for_update(key_share=True))).scalar_one()
        _refuse_live(lot, lot.platform, lot.external_id, force)
        if card is not None and source is not None:
            marked = {"reference": True} if (lot.raw or {}).get("reference") is True else {}  # a rerun keeps it
            await upsert_page(session, source.name, [card], f"{DESCRIPTOR.id}@v{source.parser_version}",
                              datetime.now(UTC), refresh_raw={card.external_id})
            lot.raw = {**(lot.raw or {}), **card.raw, **marked}
        if reference:
            lot.raw = {**(lot.raw or {}), "reference": True}
        if lot.published_at is None:
            raise ValueError("у закупки нет даты публикации: ретро-часы не выставить")
        clock = retro_clock(lot.published_at, hours_after)
        lot.raw = {**(lot.raw or {}), "retro": True, "retro_clock": clock.isoformat()}
        lot.stage = stages.COLLECTED
        lot.hard_checks = {}
        lot.excluded_reason = None
        # a replay re-decides every match: one kept from an older matcher would hide a newer rule's answer
        item_ids = select(LotItem.id).where(LotItem.lot_id == lot.id).scalar_subquery()
        await session.execute(delete(Match).where(Match.lot_item_id.in_(item_ids)))

        async def match(s, row, st):
            before = row.stage
            await hardfilter_stage(s, row, st, now=clock)
            if row.stage == before:
                await match_stage(s, row, st, shortlist=seams.get("shortlist"), validate=seams.get("validate"),
                                  **llm)

        steps = (
            (stages.COLLECTED, lambda s, row, st: prefilter_stage(s, row, st, now=clock)),
            (stages.PREFILTERED, lambda s, row, st: classify_stage(s, row, st, **llm)),
            (stages.CLASSIFIED, lambda s, row, st: read_docs_stage(s, row, st, fetch_texts=seams.get("fetch_texts"),
                                                                    **llm)),
            (stages.DOCS_READ, match),
            (stages.MATCHED, lambda s, row, st: score_stage(s, row, st, now=clock)),
            (stages.SCORED, kp_stage.handle),
        )
        for after, handler in steps:
            if lot.stage != after:
                break
            lot.stage_attempts = 2  # the last attempt: an LLM outage records unknowns instead of retrying
            await handler(session, lot, settings)
            await session.flush()
        lot.stage_attempts = 0
        lot.stage_error = None
        lot.stage_updated_at = datetime.now(UTC)
    return clock


async def _describe(sf: async_sessionmaker, result: RetroResult) -> None:
    async with sf() as session:
        lot = await session.get(Lot, result.lot_id)
        deal = (await session.execute(select(Deal).where(Deal.lot_id == lot.id))).scalar_one_or_none()
        quote = None
        if deal is not None:
            quote = (await session.execute(select(Quote).where(Quote.deal_id == deal.id)
                                           .order_by(Quote.revision.desc()).limit(1))).scalar_one_or_none()
    result.external_id, result.title, result.url = lot.external_id, lot.title, lot.url
    result.reference = (lot.raw or {}).get("reference") is True
    result.stage, result.excluded_reason = lot.stage, lot.excluded_reason
    why = (lot.hard_checks or {}).get("_why") or {}
    result.hard = {k: (lot.hard_checks.get(k), why.get(k, "")) for k in HARD_CODES if k in (lot.hard_checks or {})}
    if deal is None:
        tail = f" (исключено: {lot.excluded_reason})" if lot.excluded_reason else ""
        result.kp = "КП нет: сделка не создана" + tail
        return
    result.met, result.review_required, result.reason = deal.met, deal.review_required, deal.reason
    for code in CRITERIA_CODES:
        c = (deal.criteria or {}).get(code) or {}
        result.criteria[code] = (c.get("state"), c.get("why", ""), (c.get("evidence") or {}).get("source"))
    if quote is not None:
        result.kp = f"КП r{quote.revision}: {quote.status}, kp_status={deal.kp_status}"
        if quote.note:
            result.kp += f" ({quote.note})"
    elif lot.stage == stages.EXCLUDED:
        result.kp = f"КП нет: закупка исключена ({lot.excluded_reason})"
    elif deal.review_required:
        result.kp = "КП нет: нужна проверка менеджера (автоматическое КП только без открытых проверок)"
    elif deal.met != 5:
        result.kp = f"КП нет: автоматическое КП только для 5/5 (здесь {deal.met}/5); менеджер может запросить КП"
    else:
        result.kp = f"КП нет: kp_status={deal.kp_status}"


async def run_retro(sf: async_sessionmaker, settings: Settings, source: UtpSbastSource, idents: Sequence[str], *,
                    hours_after: float = 1.0, reference: bool = False, force: bool = False,
                    **seams) -> list[RetroResult]:
    """Ingest and run every need; one need's failure is reported and the others go on. A need that is already a
    live (not retro) lot is refused unless `force`."""
    out = []
    for ident in idents:
        result = RetroResult(ident=str(ident))
        try:
            result.lot_id, card = await _prepare(sf, source, ident, force)
            result.clock = await _pipeline(sf, settings, result.lot_id, hours_after, card=card, source=source,
                                           reference=reference, force=force, **seams)
            await _describe(sf, result)
        except Exception as exc:  # noqa: BLE001 - reported per need
            log.warning("retro %s: %s: %s", ident, type(exc).__name__, exc)
            result.error = f"{type(exc).__name__}: {exc}"[:500]
            if result.lot_id is not None:
                try:
                    await _describe(sf, result)
                except Exception:  # noqa: BLE001
                    log.exception("retro %s: describe failed", ident)
        out.append(result)
    return out


def format_result(r: RetroResult) -> str:
    lines = [f"РЕТРО СберB2B {r.ident}: {r.title or ''}".rstrip()]
    if r.url:
        lines.append(f"  {r.url}  (lot id {r.lot_id}, external_id {r.external_id})")
    if r.clock:
        lines.append(f"  оценка на момент {r.clock.astimezone(MSK):%d.%m.%Y %H:%M} МСК (публикация + сдвиг)")
    if r.error:
        lines.append(f"  ошибка: {r.error}")
    if r.stage:
        lines.append(f"  стадия: {r.stage}" + (f", исключено: {r.excluded_reason}" if r.excluded_reason else ""))
    if r.met is not None:
        lines.append(f"  соответствие: {r.met}/5" + (", нужна проверка менеджера" if r.review_required else ""))
    for code, (state, why) in r.hard.items():
        lines.append(f"    {code} {state} - {why}")
    for code, (state, why, source) in r.criteria.items():
        lines.append(f"    {code} {state} - {why}" + (f" [{source}]" if source else ""))
    if r.reason:
        lines.append(f"  причина: {r.reason}")
    if r.kp:
        lines.append(f"  {r.kp}")
    if r.reference:
        lines.append("  на витрине «Идеальные заявки» (снять: python -m mprobot.retro unmark "
                     f"{r.lot_id})")
    return "\n".join(lines)


async def set_reference(sf: async_sessionmaker, lot_ids: Sequence[int], on: bool) -> dict[int, str]:
    """Mark (on) or unmark retro lots for the public showcase; returns lot id -> outcome, one transaction."""
    out = {}
    async with sf() as session, session.begin():
        for lot_id in lot_ids:
            lot = (await session.execute(
                select(Lot).where(Lot.id == lot_id).with_for_update(key_share=True))).scalar_one_or_none()
            if lot is None:
                out[lot_id] = "нет такой закупки"
                continue
            raw = dict(lot.raw or {})
            if on:
                if raw.get("retro") is not True:
                    out[lot_id] = "не ретро-закупка: на витрину не ставится"
                    continue
                raw["reference"] = True
                out[lot_id] = "на витрине"
            else:
                raw.pop("reference", None)
                out[lot_id] = "снята с витрины"
            lot.raw = raw
    return out


MARK_COMMANDS = ("mark", "unmark")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in MARK_COMMANDS:
        parser = argparse.ArgumentParser(prog=f"python -m mprobot.retro {argv[0]}",
                                         description="put retro lots in (mark) or out of (unmark) the showcase")
        parser.add_argument("lot_ids", nargs="+", type=int, help="lot ids (printed by the retro run)")
        args = parser.parse_args(argv[1:])
        args.command = argv[0]
        return args
    parser = argparse.ArgumentParser(prog="python -m mprobot.retro", description=__doc__.split("\n\n")[0])
    parser.add_argument("feed", choices=FEEDS)
    parser.add_argument("ids", nargs="+", help="need numbers or uuids")
    parser.add_argument("--hours-after", type=float, default=1.0, help="rule clock = publication + N hours")
    parser.add_argument("--reference", action="store_true",
                        help="show the lots in the public showcase «Идеальные заявки»")
    parser.add_argument("--force", action="store_true",
                        help="replay a need that is already a live (not retro) lot, overwriting it")
    args = parser.parse_intermixed_args(argv)
    args.command = "run"
    return args


async def _mark_main(args: argparse.Namespace) -> int:
    from mprobot.config import get_settings
    from mprobot.db.session import make_engine, make_session_factory

    engine = make_engine(get_settings().database_url)
    try:
        out = await set_reference(make_session_factory(engine), args.lot_ids, args.command == "mark")
    finally:
        await engine.dispose()
    for lot_id, outcome in out.items():
        print(f"lot {lot_id}: {outcome}")
    ok = {"mark": "на витрине", "unmark": "снята с витрины"}[args.command]
    return 0 if all(v == ok for v in out.values()) else 1


async def _main(args: argparse.Namespace) -> int:
    if args.command in MARK_COMMANDS:
        return await _mark_main(args)
    from mprobot.config import get_settings
    from mprobot.db.session import make_engine, make_session_factory
    from mprobot.sources.http import build_client

    settings = get_settings()
    engine = make_engine(settings.database_url)
    client = build_client(settings, DESCRIPTOR)
    try:
        source = DESCRIPTOR.factory(settings, client)
        results = await run_retro(make_session_factory(engine), settings, source, args.ids,
                                  hours_after=args.hours_after, reference=args.reference, force=args.force)
    finally:
        await client.aclose()
        await engine.dispose()
    for r in results:
        print(format_result(r))
        print()
    return 1 if any(r.error for r in results) else 0


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return asyncio.run(_main(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
