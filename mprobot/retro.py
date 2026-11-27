"""Retro ingest: run the whole pipeline on past lots, judged as of their publication.

    python -m mprobot.retro sberb2b 43005583 [more numbers or uuids ...] [--hours-after 1]

For each need: read the СберB2B card by number or uuid (utp_sbast plugin, RU transport), upsert it as a lot of
platform `utp_sbast` with `raw.feed = "sberb2b"` and `raw.retro = true`, then run the worker's own stage
handlers prefilter -> classify -> read_docs -> hard filters + match -> score -> КП with the clock set to the lot's
publication time + `--hours-after` (H5 and C4 are judged as a real-time run would have judged them), and print
the deal: met x/5, every check with its state, the КП status or why there is none.

Honesty: the rule clock is moved and stored in raw.retro_clock; the КП deadline of a retro lot is judged at that
clock too (`kp.render.kp_clock`), so the whole chain up to the КП files runs as it would have then. Only a 5/5 deal
gets an automatic КП. Retro lots are marked «ретро» everywhere and never mailed (their real deadline has passed).
Isolation: the ingest commits the lot parked in `review` (the worker runs no step on it), then the pipeline runs
in ONE transaction that holds the lot row lock (the worker's SKIP LOCKED passes it by); a failure rolls the run
back and is printed. Retro deals carry `retro: true` in the API (badge «ретро» in the web app) and, with their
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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.core.runner import ensure_platform, upsert_page
from mprobot.core.score import CRITERIA_CODES, HARD_CODES
from mprobot.core.stage_llm import classify_stage, match_stage, read_docs_stage
from mprobot.core.stage_rules import hardfilter_stage, prefilter_stage, score_stage
from mprobot.db.models import Deal, Lot, Quote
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


async def _ingest(sf: async_sessionmaker, source: UtpSbastSource, ident: str) -> int:
    lot = await source.fetch_need(ident, retro=True)
    now = datetime.now(UTC)
    async with sf() as session, session.begin():
        await ensure_platform(session, DESCRIPTOR)
        await upsert_page(session, source.name, [lot], f"{DESCRIPTOR.id}@v{source.parser_version}", now)
        row = (await session.execute(select(Lot).where(
            Lot.platform == source.name, Lot.external_id == lot.external_id).with_for_update(key_share=True)
        )).scalar_one()
        row.raw = {**(row.raw or {}), **lot.raw, "retro": True}
        row.stage = PARKED
        row.stage_error = None
        row.stage_attempts = 0
        return row.id


async def _pipeline(sf: async_sessionmaker, settings: Settings, lot_id: int, hours_after: float,
                    **seams) -> datetime:
    """All steps in one transaction under the lot lock; returns the rule clock used."""
    llm = {"chain_factory": seams.get("chain_factory")}
    async with sf() as session, session.begin():
        lot = (await session.execute(
            select(Lot).where(Lot.id == lot_id).with_for_update(key_share=True))).scalar_one()
        if lot.published_at is None:
            raise ValueError("у закупки нет даты публикации: ретро-часы не выставить")
        clock = retro_clock(lot.published_at, hours_after)
        lot.raw = {**(lot.raw or {}), "retro": True, "retro_clock": clock.isoformat()}
        lot.stage = stages.COLLECTED
        lot.hard_checks = {}
        lot.excluded_reason = None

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
                    hours_after: float = 1.0, **seams) -> list[RetroResult]:
    """Ingest and run every need; one need's failure is reported and the others go on."""
    out = []
    for ident in idents:
        result = RetroResult(ident=str(ident))
        try:
            result.lot_id = await _ingest(sf, source, ident)
            result.clock = await _pipeline(sf, settings, result.lot_id, hours_after, **seams)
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
    return "\n".join(lines)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m mprobot.retro", description=__doc__.split("\n\n")[0])
    parser.add_argument("feed", choices=FEEDS)
    parser.add_argument("ids", nargs="+", help="need numbers or uuids")
    parser.add_argument("--hours-after", type=float, default=1.0, help="rule clock = publication + N hours")
    return parser.parse_args(argv)


async def _main(args: argparse.Namespace) -> int:
    from mprobot.config import get_settings
    from mprobot.db.session import make_engine, make_session_factory
    from mprobot.sources.http import build_client

    settings = get_settings()
    engine = make_engine(settings.database_url)
    client = build_client(settings, DESCRIPTOR)
    try:
        source = DESCRIPTOR.factory(settings, client)
        results = await run_retro(make_session_factory(engine), settings, source, args.ids,
                                  hours_after=args.hours_after)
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
