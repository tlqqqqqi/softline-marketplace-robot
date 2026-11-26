"""Pipeline stages 3-5 that call the LLM: classify, read_docs, match. Functions only; worker.py wires them.

Handler contract (worker): `async def handler(session, lot, settings)`; extra keyword arguments are test /
wiring seams with working defaults (`functools.partial` if the integrator wants to inject them).

Outputs read by the next lanes:
- analyses(task="classify").result = Classification fields + "status" (ok | failed | skipped);
- analyses(task="read_docs").result = {"status", "facts": merged term fields + complexity flags +
  tz_complexity, "filled_from_docs": [...], "docs": [DocText.ref()], "doc_risks": [...]}; status is ok |
  no_docs | not_needed | docs_unavailable | failed | skipped. Score reads `facts` as the lot's terms.
- matches: one row per lot_item (offer_id None = no match; needs_check = manager check).
- lots.evidence[field] gets {quote, source: llm|attachment, url, captured_at, extractor} for fields that
  had no evidence yet.

Failures: classify and read_docs re-raise a dead chain for the worker to retry, and on the last attempt
record unknowns and move on (downstream treats unknown as manager review). LLM off (no key) records
unknowns at once. match never fails on the LLM: an unanswered item is a needs_check match.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.core.docs_text import DocText, fetch_doc_texts
from mprobot.db.models import Analysis, Lot, LotItem, Match
from mprobot.llm.calllog import DbCallLog
from mprobot.llm.chain import ChainDead, LlmChain, make_chain, make_openrouter_client
from mprobot.llm.tasks import (
    CLASSIFY_SCHEMA_NAME,
    COMPLEXITY_FLAGS,
    PICK_SKU_SCHEMA_NAME,
    READ_DOCS_SCHEMA_NAME,
    TERM_FIELDS,
    Classification,
    DocFacts,
    SkuPick,
    classify,
    pick_sku,
    read_docs,
)

ChainFactory = Callable[[str], LlmChain]
FetchTexts = Callable[[Lot, Settings], Awaitable[list[DocText]]]
Shortlist = Callable[..., Any]

# mirrors worker.MAX_STAGE_ATTEMPTS (not imported: worker imports this module once wired)
_MAX_ATTEMPTS = 3
SHORTLIST_LIMIT = 20


class StageRetry(RuntimeError):
    """The LLM chain is dead for this lot; the worker records the attempt and retries later."""


# ---------------------------------------------------------------- shared helpers

@asynccontextmanager
async def _chains(session: AsyncSession, settings: Settings,
                  chain_factory: ChainFactory | None) -> AsyncIterator[ChainFactory]:
    if chain_factory is not None:
        yield chain_factory
        return
    client = make_openrouter_client(settings)
    log = DbCallLog(async_sessionmaker(session.bind, expire_on_commit=False))
    try:
        yield lambda role: make_chain(settings, log, role=role, client=client)  # type: ignore[arg-type]
    finally:
        await client.aclose()


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=lambda v: str(v) if isinstance(
        v, (Decimal, datetime)) else repr(v)))


async def _items(session: AsyncSession, lot: Lot) -> Sequence[LotItem]:
    return (await session.execute(select(LotItem).where(LotItem.lot_id == lot.id)
                                  .order_by(LotItem.position))).scalars().all()


def lot_payload(lot: Lot, items: Sequence[LotItem]) -> dict:
    """The lot JSON the classifier sees: material fields + items, no raw blobs."""
    payload = {
        "title": lot.title, "customer": lot.customer_name, "region": lot.region,
        "nmc": None if lot.nmc is None else str(lot.nmc), "nmc_with_vat": lot.nmc_with_vat,
        "procedure_type": lot.procedure_type, "msp_only": lot.msp_only,
        "kp_deadline": lot.kp_deadline.isoformat() if lot.kp_deadline else None,
        "items": [{"name": i.name, "qty": None if i.qty is None else str(i.qty), "unit": i.unit}
                  for i in items[:50]],
        "payment_text": lot.payment_text, "contract_text": lot.contract_text,
        "requirements_text": lot.requirements_text, "delivery_text": lot.delivery_text,
        "kp_validity_text": lot.kp_validity_text,
        "docs": [d.get("name") for d in (lot.docs or [])][:20],
    }
    return {k: v for k, v in payload.items() if v not in (None, "", [])}


async def _write_analysis(session: AsyncSession, lot: Lot, task: str, result: dict, version: str,
                          call_id: int | None) -> None:
    await session.execute(delete(Analysis).where(Analysis.lot_id == lot.id, Analysis.task == task,
                                                 Analysis.lot_hash == lot.content_hash))
    session.add(Analysis(lot_id=lot.id, task=task, result=_json_safe(result), prompt_version=version,
                         lot_hash=lot.content_hash, llm_call_id=call_id))
    await session.flush()


async def _latest(session: AsyncSession, lot: Lot, task: str) -> Analysis | None:
    rows = (await session.execute(select(Analysis).where(Analysis.lot_id == lot.id, Analysis.task == task)
                                  .order_by(Analysis.id.desc()))).scalars().all()
    for row in rows:  # prefer the current lot version
        if row.lot_hash == lot.content_hash:
            return row
    return rows[0] if rows else None


def _add_evidence(lot: Lot, quotes: list[tuple[str, str, str]], source: str, extractor: str) -> None:
    """quotes: (field, quote, url). Existing evidence (listing/card) wins."""
    if not quotes:
        return
    evidence = dict(lot.evidence or {})
    now = datetime.now(UTC).isoformat()
    for field, quote, url in quotes:
        if field not in evidence:
            evidence[field] = {"quote": quote, "source": source, "url": url, "captured_at": now,
                               "extractor": extractor}
    lot.evidence = evidence


def _last_attempt(lot: Lot) -> bool:
    return (lot.stage_attempts or 0) + 1 >= _MAX_ATTEMPTS


# ---------------------------------------------------------------- classify

async def classify_stage(session: AsyncSession, lot: Lot, settings: Settings, *,
                         chain_factory: ChainFactory | None = None) -> None:
    items = await _items(session, lot)
    if chain_factory is None and not settings.llm_enabled:
        result, status, call_id = Classification.unknown(), "skipped", None
    else:
        async with _chains(session, settings, chain_factory) as chains:
            try:
                result, meta = await classify(lot_payload(lot, items), chain=chains("small"), lot_id=lot.id)
                status, call_id = "ok", meta.call_id
            except ChainDead as exc:
                if not _last_attempt(lot):
                    raise StageRetry(f"classify: {exc}") from exc
                result, status, call_id = Classification.unknown(), "failed", None
    await _write_analysis(session, lot, "classify", {**result.model_dump(mode="json"), "status": status},
                          CLASSIFY_SCHEMA_NAME, call_id)
    _add_evidence(lot, [(e.field, e.quote, lot.url) for e in result.evidence], "llm", CLASSIFY_SCHEMA_NAME)
    lot.stage = stages.CLASSIFIED


# ---------------------------------------------------------------- read_docs

async def _default_fetch_texts(lot: Lot, settings: Settings) -> list[DocText]:
    from mprobot.sources.base import TransportConfigError
    from mprobot.sources.http import RateLimiter, build_client
    from mprobot.sources.registry import load_descriptors

    descriptor = load_descriptors().get(lot.platform)
    if descriptor is None:
        return []
    try:
        client = build_client(settings, descriptor)
    except TransportConfigError:
        return []
    try:
        return await fetch_doc_texts(client, lot.docs or [], max_bytes=settings.attachment_max_bytes,
                                     timeout=settings.attachment_timeout_seconds, limiter=RateLimiter(1.0))
    finally:
        await client.aclose()


def _known_terms(lot_row: Analysis | None) -> Classification:
    if lot_row is None:
        return Classification.unknown()
    data = {k: v for k, v in lot_row.result.items() if k in Classification.model_fields}
    try:
        return Classification.model_validate(data)
    except ValueError:
        return Classification.unknown()


def _merged(known: Classification, facts: DocFacts | None) -> tuple[dict, list[str]]:
    merged: dict[str, Any] = {name: getattr(known, name) for name in TERM_FIELDS}
    merged.update({"is_software": known.is_software, "vendor": known.vendor})
    filled = []
    if facts is not None:
        for name in known.missing_fields():
            value = getattr(facts, name)
            if value not in (None, "unknown"):
                merged[name] = value
                filled.append(name)
    for flag in COMPLEXITY_FLAGS:
        merged[flag] = getattr(facts, flag) if facts else None
    merged["tz_complexity"] = facts.tz_complexity if facts else "unknown"
    return merged, filled


async def read_docs_stage(session: AsyncSession, lot: Lot, settings: Settings, *,
                          chain_factory: ChainFactory | None = None, fetch_texts: FetchTexts | None = None) -> None:
    known = _known_terms(await _latest(session, lot, "classify"))
    facts: DocFacts | None = None
    texts: list[DocText] = []
    call_id = None
    if not lot.docs:
        status = "no_docs"
    elif chain_factory is None and not settings.llm_enabled:
        status = "skipped"
    else:
        # tz_complexity comes only from documents, so a lot with docs is always read
        texts = await (fetch_texts or _default_fetch_texts)(lot, settings)
        readable = [t for t in texts if t.text.strip()]
        if not readable:
            status = "docs_unavailable"
        else:
            async with _chains(session, settings, chain_factory) as chains:
                try:
                    facts, meta = await read_docs(lot_payload(lot, []), readable, known=known, chain=chains("big"),
                                                  lot_id=lot.id)
                    status, call_id = "ok", meta.call_id
                except ChainDead as exc:
                    if not _last_attempt(lot):
                        raise StageRetry(f"read_docs: {exc}") from exc
                    status = "failed"
            if facts is not None:
                _add_evidence(lot, [(e.field, e.quote, readable[e.doc - 1].url) for e in facts.evidence],
                              "attachment", READ_DOCS_SCHEMA_NAME)
    merged, filled = _merged(known, facts)
    result = {"status": status, "facts": merged, "filled_from_docs": filled, "docs": [t.ref() for t in texts],
              "doc_risks": facts.risks if facts else []}
    await _write_analysis(session, lot, "read_docs", result, READ_DOCS_SCHEMA_NAME, call_id)
    lot.stage = stages.DOCS_READ


# ---------------------------------------------------------------- match

def _default_shortlist() -> Shortlist:
    from mprobot.catalog.search import shortlist  # built by the catalog lane

    return shortlist


def _method(pick: SkuPick, candidates: list) -> str:
    if not candidates:
        return "trgm"
    return "fallback" if pick.escalated else "llm"


async def match_stage(session: AsyncSession, lot: Lot, settings: Settings, *,
                      chain_factory: ChainFactory | None = None, shortlist: Shortlist | None = None) -> None:
    search = shortlist or _default_shortlist()
    terms = await _latest(session, lot, "read_docs") or await _latest(session, lot, "classify")
    vendor = None
    if terms is not None:
        vendor = (terms.result.get("facts") or terms.result).get("vendor")
    items = await _items(session, lot)
    llm_on = chain_factory is not None or settings.llm_enabled
    async with _chains(session, settings, chain_factory) as chains:
        chain = chains("big") if llm_on and items else None
        for item in items:
            found = search(session, item.name, item.qty, vendor_hint=vendor, limit=SHORTLIST_LIMIT)
            candidates = list(await found if inspect.isawaitable(found) else found)
            if chain is None:
                pick = SkuPick(offer_id=None, confidence=0.0, needs_check=True,
                               reason="LLM выключен: выберите позицию из списка кандидатов")
            else:
                pick = await pick_sku({"name": item.name, "qty": item.qty, "unit": item.unit}, candidates,
                                      chain=chain, lot_id=lot.id)
            sku = next((c.get("sku") for c in candidates if str(c.get("offer_id")) == pick.offer_id), None)
            values = dict(
                offer_id=pick.offer_id, sku=sku, confidence=Decimal(str(round(pick.confidence, 3))),
                method=_method(pick, candidates), reason=pick.reason, needs_check=pick.needs_check,
                shortlist=_json_safe(candidates), llm_call_id=pick.call_id,
            )
            await session.execute(
                insert(Match).values(lot_item_id=item.id, **values)
                .on_conflict_do_update(index_elements=[Match.lot_item_id],
                                       set_={**values, "created_at": datetime.now(UTC)})
            )
    lot.stage = stages.MATCHED


__all__ = ["PICK_SKU_SCHEMA_NAME", "StageRetry", "classify_stage", "lot_payload", "match_stage", "read_docs_stage"]
