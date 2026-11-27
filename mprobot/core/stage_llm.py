"""Pipeline stages 3-5 that call the LLM: classify, read_docs, match. Functions only; worker.py wires them.

Handler contract (worker): `async def handler(session, lot, settings)`; extra keyword arguments are test /
wiring seams with working defaults (`functools.partial` if the integrator wants to inject them).

Outputs read by the next lanes:
- analyses(task="classify").result = Classification fields + "status" (ok | failed | skipped);
- analyses(task="read_docs").result = {"status", "facts": merged term fields + complexity flags +
  tz_complexity, "filled_from_docs": [...], "docs": [DocText.ref()], "doc_risks": [...]}; status is ok |
  no_docs | not_needed | docs_unavailable | failed | skipped | skipped_not_promising (the gate in docs_read:
  only promising lots or a manager request are read). Score reads `facts` as the lot's terms; "quotes" lists the
  verified quotes [{field, quote, doc_index, name, url}].
- matches: one row per lot_item (offer_id None = no match; needs_check = manager check).
- lots.evidence[field] gets {quote, source: llm|attachment, url, captured_at, extractor} for fields that
  had no evidence yet.

Failures: classify and read_docs re-raise a chain that ran out of retries on temporary errors (timeouts,
5xx, 429) for the worker to retry, and on the last attempt record unknowns and move on. A permanent failure
(bad output after the fallback, 4xx) is not retried: unknowns with status "failed" and needs_check at once.
Downstream treats unknown as manager review. LLM off (no key) records unknowns at once. match never fails
on the LLM's output: an unanswered item is a needs_check match; an outage after retries raises StageRetry
like the other stages (on the last attempt the item becomes needs_check).

Only analyses of the current lot version (`lot_hash == lots.content_hash`) are read. Attachment texts are
cached per (lot id, content hash) in-process, so a worker retry does not download them again, and the whole
fetch has one wall-time budget (`DOC_FETCH_BUDGET_SECONDS`) because it runs inside the worker's lot
transaction.

match: at most `MAX_MATCH_ITEMS` items and `MATCH_CALL_BUDGET` provider requests per lot, the budget checked
before every request (retries and escalation included); overflow items are needs_check without a call.
Items already matched for the current lot version are skipped (the `match` analysis lists them).
A model pick is accepted only after the deterministic catalog check (`validate_pick`:
licence type, term, quantity band); fail or unknown -> needs_check.
"""

from __future__ import annotations

import dataclasses
import functools
import inspect
import json
import re
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.catalog.tier import TIER_CONFIDENCE, TIER_KEY, out_of_band_pick, tier_swap
from mprobot.config import Settings
from mprobot.core import docs_read, stages
from mprobot.core.docs_text import DocText, fetch_doc_texts
from mprobot.db.models import Analysis, Lot, LotItem, Match
from mprobot.llm.calllog import DbCallLog
from mprobot.llm.chain import ChainDead, LlmChain, make_anymodel_client, make_chain, make_openrouter_client
from mprobot.llm.errors import LlmBudgetExhausted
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
# (item_text, qty, offer as a dict) -> (verdict pass|fail|unknown, reasons)
ValidatePick = Callable[[str, Any, Mapping[str, Any]], tuple[str, list[str]]]

# mirrors worker.MAX_STAGE_ATTEMPTS (not imported: worker imports this module once wired)
_MAX_ATTEMPTS = 3
SHORTLIST_LIMIT = 20
MAX_MATCH_ITEMS = 30
MATCH_CALL_BUDGET = 12
DOC_FETCH_BUDGET_SECONDS = 180.0  # documents come one at a time at the platform rate; 60 s cut slow lots short
_DOC_CACHE_SIZE = 64


class StageRetry(RuntimeError):
    """The LLM chain is dead for this lot; the worker records the attempt and retries later."""


# ---------------------------------------------------------------- shared helpers

@asynccontextmanager
async def _chains(session: AsyncSession, settings: Settings,
                  chain_factory: ChainFactory | None) -> AsyncIterator[ChainFactory]:
    if chain_factory is not None:
        yield chain_factory
        return
    client = make_openrouter_client(settings)  # one managed client per provider: each allowlists only its host
    anymodel = make_anymodel_client(settings) if settings.anymodel_api_key.get_secret_value() else None
    log = DbCallLog(async_sessionmaker(session.bind, expire_on_commit=False))
    try:
        yield lambda role: make_chain(settings, log, role=role, client=client,  # type: ignore[arg-type]
                                      anymodel_client=anymodel)
    finally:
        await client.aclose()
        if anymodel is not None:
            await anymodel.aclose()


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
    """The analysis of the current lot version only: an older version's terms are never reused."""
    return (await session.execute(
        select(Analysis).where(Analysis.lot_id == lot.id, Analysis.task == task,
                               Analysis.lot_hash == lot.content_hash)
        .order_by(Analysis.id.desc()).limit(1))).scalars().first()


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


def _retry_or_fail(task: str, exc: ChainDead, lot: Lot) -> None:
    """Raise StageRetry for a retryable dead chain unless this is the last attempt; return to record failure."""
    if exc.retryable and not _last_attempt(lot):
        raise StageRetry(f"{task}: {exc}") from exc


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
                _retry_or_fail("classify", exc, lot)
                result, status, call_id = Classification.unknown(), "failed", None
    await _write_analysis(session, lot, "classify", {**result.model_dump(mode="json"), "status": status,
                                                     "needs_check": status == "failed"},
                          CLASSIFY_SCHEMA_NAME, call_id)
    _add_evidence(lot, [(e.field, e.quote, lot.url) for e in result.evidence], "llm", CLASSIFY_SCHEMA_NAME)
    lot.stage = stages.CLASSIFIED


# ---------------------------------------------------------------- read_docs

# state-adjacent platforms block an IP after a burst; the gov proxy is shared, so documents go as slowly as listings
GOV_DOC_RATE = 0.1  # requests per second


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
        # only the platform's own hosts: an empty allowlist (fixture/direct) fetches nothing
        return await fetch_doc_texts(client, lot.docs or [], max_bytes=settings.attachment_max_bytes,
                                     timeout=settings.attachment_timeout_seconds,
                                     allowlist=descriptor.allowlist, total_timeout=DOC_FETCH_BUDGET_SECONDS,
                                     limiter=RateLimiter(GOV_DOC_RATE if descriptor.transport == "gov" else 1.0))
    finally:
        await client.aclose()


class DocTextCache:
    """Extracted attachment texts per (lot id, content hash), so a worker retry does not refetch. Bounded LRU,
    in-process (a restart refetches once)."""

    def __init__(self, size: int = _DOC_CACHE_SIZE) -> None:
        self.size = size
        self._data: OrderedDict[tuple[int, str], list[DocText]] = OrderedDict()

    def get(self, lot: Lot) -> list[DocText] | None:
        key = (lot.id, lot.content_hash)
        if key in self._data:
            self._data.move_to_end(key)
            return self._data[key]
        return None

    def put(self, lot: Lot, texts: list[DocText]) -> None:
        self._data[(lot.id, lot.content_hash)] = texts
        self._data.move_to_end((lot.id, lot.content_hash))
        while len(self._data) > self.size:
            self._data.popitem(last=False)

    def drop(self, lot: Lot) -> None:
        self._data.pop((lot.id, lot.content_hash), None)


DOC_TEXT_CACHE = DocTextCache()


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
                          chain_factory: ChainFactory | None = None, fetch_texts: FetchTexts | None = None,
                          doc_cache: DocTextCache | None = None) -> None:
    cache = DOC_TEXT_CACHE if doc_cache is None else doc_cache
    known = _known_terms(await _latest(session, lot, "classify"))
    request = await docs_read.open_request(session, lot.id)  # the manager asked: read whatever the gate says
    facts: DocFacts | None = None
    texts: list[DocText] = []
    quotes: list[dict] = []
    conditions: list[dict] = []  # purchase nuances, each with a verified quote (deal page «Дополнительные условия»)
    summaries: list[dict] = []  # one or two sentences per read document
    call_id = None
    needs_check = False
    if not lot.docs:
        status = "no_docs"
    elif chain_factory is None and not settings.llm_enabled:
        status = "skipped"
    elif request is None and not await docs_read.lot_is_promising(session, lot, settings):
        status = docs_read.SKIPPED_NOT_PROMISING
    else:
        if request is not None:
            await docs_read.mark_running(session, request)
        cached = cache.get(lot)
        if cached is None:
            cached = await (fetch_texts or _default_fetch_texts)(lot, settings)
            cache.put(lot, cached)
        texts = cached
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
                    _retry_or_fail("read_docs", exc, lot)
                    status, needs_check = "failed", True
            if facts is not None:
                _add_evidence(lot, [(e.field, e.quote, readable[e.doc - 1].url) for e in facts.evidence],
                              "attachment", READ_DOCS_SCHEMA_NAME)
                quotes = [{"field": e.field, "quote": e.quote, "doc_index": readable[e.doc - 1].index,
                           "name": readable[e.doc - 1].name, "url": readable[e.doc - 1].url}
                          for e in facts.evidence]
                conditions = [{"text": c.text, "quote": c.quote, "name": readable[c.doc - 1].name,
                               "url": readable[c.doc - 1].url} for c in facts.conditions]
                summaries = [{"name": readable[x.doc - 1].name, "url": readable[x.doc - 1].url, "summary": x.summary}
                             for x in facts.doc_summaries]
    merged, filled = _merged(known, facts)
    result = {"status": status, "facts": merged, "filled_from_docs": filled, "docs": [t.ref() for t in texts],
              "doc_risks": facts.risks if facts else [], "needs_check": needs_check, "quotes": quotes,
              "conditions": conditions, "doc_summaries": summaries}
    await _write_analysis(session, lot, "read_docs", result, READ_DOCS_SCHEMA_NAME, call_id)
    if request is not None:
        docs_read.finish_request(request, status)
    cache.drop(lot)
    lot.stage = stages.DOCS_READ


# ---------------------------------------------------------------- match

def _default_shortlist() -> Shortlist:
    """The catalog shortlist with price-on-request offers: a pick on one is qualified with manual pricing
    (C5 'цена по запросу', no automatic КП); a priced offer wins a score tie."""
    from mprobot.catalog.search import shortlist  # built by the catalog lane

    return functools.partial(shortlist, include_on_request=True)


def _as_dict(candidate: Any) -> dict:
    """A shortlist row as a plain dict (mapping, or the catalog's Candidate dataclass)."""
    if isinstance(candidate, Mapping):
        return dict(candidate)
    if dataclasses.is_dataclass(candidate) and not isinstance(candidate, type):
        return dataclasses.asdict(candidate)
    return dict(vars(candidate))


def default_validate_pick(item_text: str, qty: Any, offer: Mapping[str, Any]) -> tuple[str, list[str]]:
    """The catalog lane's deterministic check; without it (not merged yet) every pick is 'unknown'."""
    try:
        from mprobot.catalog.validate import OfferFacts, validate_pick
    except ImportError:
        return "unknown", ["проверка позиции каталога недоступна"]
    row = SimpleNamespace(**{k: offer.get(k) for k in ("license_type", "term_months", "min_qty", "max_qty", "name",
                                                         "seats", "perpetual")}, raw=offer.get("raw") or {})
    verdict = validate_pick(item_text, None if qty is None else float(qty), OfferFacts.from_row(row))
    return verdict.verdict, list(verdict.reasons)


class _BudgetedProvider:
    """The per-lot LLM budget, checked before EVERY provider request (retries and escalation included):
    once `limit` requests are spent, the next one raises LlmBudgetExhausted instead of being sent."""

    def __init__(self, inner: Any, limit: int, *, shared: _BudgetedProvider | None = None) -> None:
        self.inner = inner
        self.limit = limit
        self.calls = 0
        self._shared = shared  # a second provider (the chain's fallback) spends the same lot budget

    @property
    def _root(self) -> _BudgetedProvider:
        return self._shared._root if self._shared is not None else self

    @property
    def spent(self) -> bool:
        root = self._root
        return root.calls >= root.limit

    async def complete(self, **kwargs: Any) -> Any:
        if self.spent:
            raise LlmBudgetExhausted(f"lot request budget of {self.limit} spent")
        self._root.calls += 1
        return await self.inner.complete(**kwargs)


def _method(pick: SkuPick, candidates: list) -> str:
    if not candidates:
        return "trgm"
    return "fallback" if pick.escalated else "llm"


_BUDGET_REASON = "лимит запросов к модели на лот исчерпан: подберите вручную"


def _no_call(reason: str) -> SkuPick:
    return SkuPick(offer_id=None, confidence=0.0, needs_check=True, reason=reason)


_DERIVED_REASON = "позиция выделена из названия лота (позиций в лоте нет), количество не указано"


async def _title_item(session: AsyncSession, lot: Lot, facts: Mapping[str, Any]) -> LotItem | None:
    """A software lot published without items (b2b-center, some tektorg lots) is matched by its title as one
    line, quantity unknown, at position 0. The match analysis lists it under `derived_items`. A re-collect of a
    changed lot rewrites items by position (the source's first item replaces it, or no items drop it and the
    lot is matched again), so the line is never duplicated."""
    title = (lot.title or "").strip()
    if not title or facts.get("is_software") is False:
        return None
    item = LotItem(lot_id=lot.id, position=0, name=title, qty=None, unit=None)
    session.add(item)
    await session.flush()
    return item


_TITLE_CONTEXT_REASON = "позиция общая, подбор по названию лота"
_WORD = re.compile(r"[0-9a-zа-яё+]+", re.I)
# Procurement boilerplate, as 6-letter stems: a line made only of these names no product. The list is closed on
# purpose: any other word (a product, a vendor, an edition, a Latin token) makes the line specific.
_GENERIC_STEMS = frozenset({
    "услуги", "услуга", "оказан", "предос", "постав", "закупк", "закупа", "приобр", "переда", "продле", "обновл",
    "лиценз", "право", "права", "прав", "неискл", "исключ", "просто", "просты", "исполь", "компью", "програ",
    "обеспе", "продук", "электр", "экземп", "единиц", "товар", "товаро", "работы", "выполн", "технич", "поддер",
    "сопров", "подпис", "доступ", "ключ", "ключей", "ключа", "сертиф", "срок", "год", "года", "лет", "мес",
    "месяце", "месяца", "для", "нужд", "ктру", "окпд", "окпд2", "код",
    "при", "без", "или", "and", "the", "for", "softwa", "licens", "licenc",
})


# short words that name no product; any other short token ('1С', 'R7', 'PT') is kept as product evidence
_SHORT_STOP = frozenset({"по", "на", "в", "во", "за", "с", "со", "к", "и", "до", "от", "из", "о", "об", "у", "а",
                         "шт", "ед", "г", "гг", "мс", "of", "to", "on", "in", "a"})


def _content_stems(text: str) -> set[str]:
    """Words of a line as 6-letter stems (numbers and short stop words such as 'ПО', 'на' dropped)."""
    words = _WORD.findall((text or "").lower().replace("ё", "е"))
    return {w[:6] for w in words if not w.isdigit() and w not in _SHORT_STOP}


def generic_item_line(item_name: str, title: str) -> bool:
    """An item line that names no product ('Услуги по предоставлению лицензий на ... программное обеспечение')
    while the lot title does ('... “СУБД Postgres Pro”'): such a line is matched with the title as context.
    Conservative: one non-boilerplate word in the line keeps it specific and untouched."""
    if _content_stems(item_name) - _GENERIC_STEMS:
        return False
    return bool(_content_stems(title) - _GENERIC_STEMS)


async def match_stage(session: AsyncSession, lot: Lot, settings: Settings, *,
                      chain_factory: ChainFactory | None = None, shortlist: Shortlist | None = None,
                      validate: ValidatePick | None = None) -> None:
    search = shortlist or _default_shortlist()
    check = validate or default_validate_pick
    terms = await _latest(session, lot, "read_docs") or await _latest(session, lot, "classify")
    facts = (terms.result.get("facts") or terms.result) if terms is not None else {}
    vendor = facts.get("vendor")
    items = list(await _items(session, lot))
    done_row = await _latest(session, lot, "match")
    done = set((done_row.result.get("decided") or []) if done_row else [])
    derived = [d for d in ((done_row.result.get("derived_items") or []) if done_row else [])
               if any(i.id == d.get("lot_item_id") for i in items)]
    if not items and (title_item := await _title_item(session, lot, facts)) is not None:
        items = [title_item]
        derived = [{"lot_item_id": title_item.id, "source": "title"}]
    derived_ids = {d["lot_item_id"] for d in derived}
    existing = set((await session.execute(select(Match.lot_item_id).where(
        Match.lot_item_id.in_([i.id for i in items])))).scalars().all()) if items else set()
    decided: list[int] = []
    llm_on = chain_factory is not None or settings.llm_enabled
    async with _chains(session, settings, chain_factory) as chains:
        chain = chains("big") if llm_on and items else None
        counter = None
        if chain is not None:
            fallback = getattr(chain, "fallback_provider", chain.provider)
            counter = _BudgetedProvider(chain.provider, MATCH_CALL_BUDGET)
            chain.fallback_provider = (counter if fallback is chain.provider
                                       else _BudgetedProvider(fallback, MATCH_CALL_BUDGET, shared=counter))
            chain.provider = counter  # type: ignore[assignment]
        for position, item in enumerate(items):
            if item.id in done and item.id in existing:  # matched for this lot version already
                decided.append(item.id)
                continue
            title = (lot.title or "").strip()
            by_title = item.id not in derived_ids and generic_item_line(item.name, title)
            # a generic line: the title alone is the query (the line's boilerplate only dilutes trigram similarity)
            query = title if by_title else item.name
            payload = {"name": item.name, "qty": item.qty, "unit": item.unit}
            if by_title:
                payload["lot_title"] = title
            found = search(session, query, item.qty, vendor_hint=vendor, limit=SHORTLIST_LIMIT)
            candidates = [_as_dict(c) for c in (await found if inspect.isawaitable(found) else found)]
            final = True  # the item got its answer (a re-run skips it)
            line_text = f"{item.name} {title}" if by_title else item.name
            tier = out_of_band_pick(line_text, item.qty, candidates) if candidates else None
            method = None
            if not candidates:
                pick = _no_call("в каталоге нет кандидатов")
            elif tier is not None:  # the article's band is missing from the price list: the nearest band, no model
                pick = SkuPick(offer_id=str(tier.candidate["offer_id"]), confidence=TIER_CONFIDENCE,
                               reason=tier.reason, needs_check=False)
                method = "article"
            elif chain is None:
                pick, final = _no_call("LLM выключен: выберите позицию из списка кандидатов"), False
            elif position >= MAX_MATCH_ITEMS:
                pick, final = _no_call("слишком много позиций в лоте: подберите вручную"), False
            elif counter is not None and counter.spent:
                pick, final = _no_call(_BUDGET_REASON), False
            else:
                try:
                    pick = await pick_sku(payload, candidates, chain=chain, lot_id=lot.id)
                except LlmBudgetExhausted:
                    pick = _no_call(_BUDGET_REASON)
                except ChainDead as exc:  # pick_sku re-raises only an outage after retries
                    _retry_or_fail("match", exc, lot)
                    pick = _no_call("модель недоступна: подберите вручную")
                if pick.offer_id is not None:
                    offer = next((c for c in candidates if str(c.get("offer_id")) == pick.offer_id), {})
                    verdict, reasons = check(line_text, item.qty, offer)
                    swap = tier_swap(line_text, item.qty, offer, candidates) if verdict != "pass" else None
                    if swap is not None:  # the right product, only its band is not sold: the nearest band
                        tier = swap
                        pick = pick.model_copy(update={"offer_id": str(swap.candidate["offer_id"]),
                                                       "reason": f"{pick.reason} [{swap.reason}]"})
                    elif verdict != "pass":
                        note = "; ".join(reasons) or "проверка не пройдена"
                        pick = pick.model_copy(update={"needs_check": True,
                                                       "reason": f"{pick.reason} [проверка: {verdict}: {note}]"})
                if pick.model is None:
                    final = False  # no model answered: worth another try
            if by_title:  # the product comes from the title, not the line: the manager confirms it
                pick = pick.model_copy(update={"needs_check": True,
                                               "reason": f"{_TITLE_CONTEXT_REASON}: {pick.reason}"})
            if item.id in derived_ids:  # the lot named no items: quantity unknown, the manager confirms the line
                pick = pick.model_copy(update={"needs_check": True, "reason": f"{_DERIVED_REASON}: {pick.reason}"})
            sku = next((c.get("sku") for c in candidates if str(c.get("offer_id")) == pick.offer_id), None)
            if tier is not None and pick.offer_id is not None:  # the match row has no flags: mark the entry
                candidates = [{**c, TIER_KEY: True} if str(c.get("offer_id")) == pick.offer_id else c
                              for c in candidates]
            values = dict(
                offer_id=pick.offer_id, sku=sku, confidence=Decimal(str(round(pick.confidence, 3))),
                method=method or _method(pick, candidates), reason=pick.reason, needs_check=pick.needs_check,
                shortlist=_json_safe(candidates), llm_call_id=pick.call_id,
            )
            await session.execute(
                insert(Match).values(lot_item_id=item.id, **values)
                .on_conflict_do_update(index_elements=[Match.lot_item_id],
                                       set_={**values, "created_at": datetime.now(UTC)})
            )
            if final:
                decided.append(item.id)
    await _write_analysis(session, lot, "match", {"decided": decided, "derived_items": derived,
                                                  "llm_requests": counter.calls if counter else 0},
                          PICK_SKU_SCHEMA_NAME, None)
    lot.stage = stages.MATCHED


__all__ = ["DOC_TEXT_CACHE", "MATCH_CALL_BUDGET", "MAX_MATCH_ITEMS", "PICK_SKU_SCHEMA_NAME", "DocTextCache",
           "StageRetry", "classify_stage", "default_validate_pick", "lot_payload", "match_stage", "read_docs_stage"]
