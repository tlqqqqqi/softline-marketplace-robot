"""Read side of the deal page «Документы»: read status, per-document results, the facts found with quotes."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.core import deal_flags, docs_read
from mprobot.core.docs_text import doc_error_label
from mprobot.core.text_parts import dedupe_parts
from mprobot.db.models import Analysis, Lot
from mprobot.web import schemas as S

UNKNOWN = "не раскрыто"
_STATE = {"ok": "ok", "failed": "failed", "no_docs": "no_docs", "docs_unavailable": "unavailable"}
_NOTE = {
    docs_read.SKIPPED_NOT_PROMISING: "автоматически не читались: лот не проходит отбор, можно прочитать вручную",
    "skipped": "ИИ отключён, документы не читались",
    "not_needed": "условия уже известны из карточки",
}
_FLAGS = {"onsite_work": "работы на месте", "training": "обучение", "integration": "интеграция",
          "custom_development": "доработка ПО", "extra_requirements_over_5_pages": "требования больше 5 страниц"}


def _days(n: Any) -> str:
    return f"{n} дн."


def _payment(f: Mapping[str, Any]) -> str:
    kind, days = f.get("payment_type"), f.get("payment_days")
    if kind == "prepay":
        return "предоплата"
    if kind in ("postpay", "mixed"):
        word = "постоплата" if kind == "postpay" else "частичная постоплата"
        return f"{word} {_days(days)}" if days is not None else f"{word}, срок не указан"
    return UNKNOWN


def _contract(f: Mapping[str, Any]) -> str:
    return {"invoice_only": "по счёту, без договора", "supplier_template": "договор поставщика",
            "customer_template": "договор заказчика"}.get(f.get("contract_format"), UNKNOWN)


def _tz(f: Mapping[str, Any]) -> str:
    value = f.get("tz_complexity")
    if value == "complex":
        flags = [label for key, label in _FLAGS.items() if f.get(key) is True]
        return "сложное" + (f": {', '.join(flags)}" if flags else "")
    return {"simple": "простое", "none": "ТЗ нет"}.get(value, UNKNOWN)


# key, label, value, fact fields that back it
_FACTS = (
    ("payment", "Оплата", _payment, ("payment_type", "payment_days")),
    ("contract", "Формат договора", _contract, ("contract_format",)),
    ("tz_complexity", "Сложность ТЗ", _tz, ("tz_complexity", *_FLAGS)),
    ("kp_validity", "Срок действия КП",
     lambda f: f"не менее {_days(f['kp_validity_min_days'])}" if f.get("kp_validity_min_days") is not None
     else UNKNOWN, ("kp_validity_min_days",)),
    ("delivery", "Срок поставки",
     lambda f: _days(f["delivery_days"]) if f.get("delivery_days") is not None else UNKNOWN, ("delivery_days",)),
)


def _quote(fields: tuple[str, ...], quotes: list, evidence: Mapping[str, Any]) -> tuple[str | None, ...]:
    for q in quotes:
        if isinstance(q, dict) and q.get("field") in fields and q.get("quote"):
            return str(q["quote"]), q.get("name"), q.get("url")
    for name in fields:  # older reads kept their quotes only in lots.evidence
        ev = evidence.get(name)
        if isinstance(ev, dict) and ev.get("source") == "attachment" and ev.get("quote"):
            return str(ev["quote"]), None, ev.get("url")
    return None, None, None


def _facts(result: Mapping[str, Any], evidence: Mapping[str, Any]) -> list[S.DocFactOut]:
    facts = result.get("facts") if isinstance(result.get("facts"), dict) else {}
    filled = set(result.get("filled_from_docs") or [])
    read = result.get("status") == "ok"
    out = []
    for key, label, render, fields in _FACTS:
        quote, name, url = _quote(fields, list(result.get("quotes") or []), evidence)
        from_docs = bool(filled & set(fields)) or (key == "tz_complexity" and read) or quote is not None
        out.append(S.DocFactOut(key=key, label=label, value=render(facts), from_docs=from_docs, quote=quote,
                                source_name=name, source_url=url))
    return out


def _docs(result: Mapping[str, Any]) -> list[S.DocReadOut]:
    out = []
    for ref in result.get("docs") or []:
        if not isinstance(ref, dict):
            continue
        error = ref.get("error")
        out.append(S.DocReadOut(name=str(ref.get("name") or "документ"), url=str(ref.get("url") or ""),
                                kind=ref.get("kind"), ok=not error, error=doc_error_label(error),
                                pages=ref.get("pages"), truncated=bool(ref.get("truncated"))))
    return out


def _at(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


async def latest_read(session: AsyncSession, lot: Lot) -> Analysis | None:
    """The newest read_docs analysis of this lot version."""
    return (await session.execute(
        select(Analysis).where(Analysis.lot_id == lot.id, Analysis.task == "read_docs",
                               Analysis.lot_hash == lot.content_hash)
        .order_by(Analysis.id.desc()).limit(1))).scalars().first()


async def docs_read_out(session: AsyncSession, lot: Lot) -> S.DocsReadOut:
    request = await docs_read.latest_request(session, lot.id)
    analysis = await latest_read(session, lot)
    result = analysis.result if analysis is not None and isinstance(analysis.result, dict) else {}
    status = result.get("status")
    note = None
    if docs_read.is_open(request):
        state = request.result["status"]
    elif status in _STATE:
        state = _STATE[status]
    elif not lot.docs:
        state = "no_docs"
    else:
        state = "never"
        note = _NOTE.get(status, "документы ещё не читались")
    req = request.result if request is not None and isinstance(request.result, dict) else {}
    return S.DocsReadOut(
        state=state, note=note, requested_at=_at(req.get("requested_at")), started_at=_at(req.get("started_at")),
        finished_at=analysis.created_at if analysis is not None and status in _STATE else None,
        docs=_docs(result), facts=_facts(result, lot.evidence or {}) if analysis is not None else [],
        risks=[str(r) for r in result.get("doc_risks") or [] if r][:10],
    )


# lot card fields shown in «Дополнительные условия» without any LLM call (СберB2B fills all three from the card)
CARD_CONDITIONS = (("delivery_text", "Поставка"), ("kp_validity_text", "Срок действия КП"),
                   ("requirements_text", "Требования"))


def _str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


async def extra_conditions_out(session: AsyncSession, lot: Lot) -> S.ExtraConditionsOut:
    """The deal page «Дополнительные условия»: the card's delivery / КП validity / requirements, the conditions the
    last read found (only those with a verified quote) and one summary per read document."""
    conditions = [S.ConditionOut(source="card", label=label, text=text)
                  for field, label in CARD_CONDITIONS if (text := dedupe_parts(_str(getattr(lot, field))))]
    analysis = await latest_read(session, lot)
    result = analysis.result if analysis is not None and isinstance(analysis.result, dict) else {}
    for c in result.get("conditions") or []:
        if isinstance(c, dict) and (text := _str(c.get("text"))) and (quote := _str(c.get("quote"))):
            conditions.append(S.ConditionOut(source="docs", text=text, quote=quote, source_name=_str(c.get("name")),
                                             source_url=_str(c.get("url"))))
    summaries = [S.DocSummaryOut(name=_str(x.get("name")) or "документ", url=_str(x.get("url")), summary=summary)
                 for x in result.get("doc_summaries") or []
                 if isinstance(x, dict) and (summary := _str(x.get("summary")))]
    flags = [S.ConditionFlagOut(key=f.key, label=f.label, hint=f.hint, state=f.state, source=f.source,
                                quote=f.quote, source_name=f.source_name, source_url=f.source_url)
             for f in deal_flags.derive(lot.raw, result)]
    return S.ExtraConditionsOut(flags=flags, conditions=conditions, doc_summaries=summaries)
