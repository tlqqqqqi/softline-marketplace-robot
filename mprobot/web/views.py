"""Read side of the API: DB rows -> response models. Shared by the JSON routes and the Excel export."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.catalog.tier import is_tier_match
from mprobot.core import exclusion
from mprobot.core.score import MANUAL_RESTORE
from mprobot.core.text_parts import dedupe_parts
from mprobot.db.models import (
    CatalogSku,
    Deal,
    KpFile,
    LlmCall,
    Lot,
    LotItem,
    Match,
    Platform,
    Quote,
    QuoteLine,
    Run,
)
from mprobot.kp.progress import kp_progress
from mprobot.kp.readiness import kp_notes, kp_readiness
from mprobot.web import schemas as S
from mprobot.web.docs_views import docs_read_out, extra_conditions_out

HARD_TITLES = {
    "H1": "Программное обеспечение",
    "H2": "НМЦ до 1 млн ₽",
    "H3": "Только КП, не конкурс",
    "H4": "Не только для МСП",
    "H5": "Успеваем подготовить КП",
}
CRITERIA_TITLES = {
    "C1": "Оплата",
    "C2": "Формат договора",
    "C3": "Сложность ТЗ",
    "C4": "Время на подготовку",
    "C5": "Есть в каталоге",
}
STATES = {"pass", "fail", "unknown"}
VAT_RATE = Decimal("0.22")  # assumed rate to bring an НМЦ «с НДС» to the ex-VAT basis
HOURS_PER_PLATFORM_WEEK = 3
EVIDENCE_SOURCES = {"listing", "card", "attachment", "llm", "manual"}


def file_url(file_id: int) -> str:
    return f"/api/files/{file_id}"


def _evidence(value) -> S.EvidenceOut | None:
    if not value:
        return None
    if isinstance(value, str):
        return S.EvidenceOut(quote=value, source="listing")
    if isinstance(value, dict) and value.get("quote"):
        src = value.get("source") if value.get("source") in EVIDENCE_SOURCES else "listing"
        return S.EvidenceOut(quote=str(value["quote"]), source=src, url=value.get("url"),
                             captured_at=value.get("captured_at"), extractor=value.get("extractor"))
    return None


def _checks(raw: dict, titles: dict[str, str], manual: frozenset[str] = frozenset()) -> list[S.CheckOut]:
    """`manual`: hard checks a manager overrode; a fail among them reads «возвращено вручную: ...»."""
    whys = (raw or {}).get("_why")
    whys = whys if isinstance(whys, dict) else {}
    out = []
    for code, title in titles.items():
        v = (raw or {}).get(code)
        if isinstance(v, str):
            v = {"state": v, "why": whys.get(code)}
        v = v if isinstance(v, dict) else {}
        state = v.get("state") if v.get("state") in STATES else "unknown"
        why = v.get("why") or ("не раскрыто" if state == "unknown" else "")
        if state == "fail" and code in manual:
            why = f"{MANUAL_RESTORE}: {why}" if why else MANUAL_RESTORE
        out.append(S.CheckOut(code=code, title=title, state=state, why=why, evidence=_evidence(v.get("evidence"))))
    return out


def _hours_left(deadline: datetime | None, now: datetime) -> float | None:
    return None if deadline is None else round((deadline - now).total_seconds() / 3600, 1)


def _list_item(deal: Deal, lot: Lot, platform_title: str, now: datetime) -> dict:
    return dict(
        id=deal.id, lot_id=lot.id, platform=lot.platform, platform_title=platform_title, url=lot.url,
        title=lot.title, customer_name=dedupe_parts(lot.customer_name), region=dedupe_parts(lot.region), nmc=lot.nmc,
        nmc_with_vat=lot.nmc_with_vat, currency=lot.currency, published_at=lot.published_at,
        kp_deadline=lot.kp_deadline, hours_left=_hours_left(lot.kp_deadline, now), met=deal.met,
        priority=deal.priority, margin=deal.margin, headroom=deal.headroom, reason=deal.reason,
        review_required=deal.review_required, kp_status=deal.kp_status, status=deal.status,
        retro=(lot.raw or {}).get("retro") is True, criteria=_checks(deal.criteria, CRITERIA_TITLES),
    )


# retro lots (past purchases replayed by `mprobot.retro`) live on the public showcase only, never in the working list
NOT_RETRO = func.coalesce(Lot.raw["retro"].astext, "false") != "true"


def _deal_query():
    return (select(Deal, Lot, Platform.title)
            .join(Lot, Lot.id == Deal.lot_id)
            .join(Platform, Platform.name == Lot.platform)
            .where(Lot.stage != "excluded"))


async def list_deals(session: AsyncSession, min_fit: int, platform: str | None = None,
                     q: str | None = None, fit: list[int] | None = None) -> S.DealList:
    met = func.coalesce(Deal.met, 0)
    stmt = _deal_query().where(NOT_RETRO, met.in_(fit) if fit else met >= min_fit)
    if platform:
        stmt = stmt.where(Lot.platform == platform)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Lot.title.ilike(like), Lot.customer_name.ilike(like), Lot.external_id.ilike(like)))
    stmt = stmt.order_by(Deal.priority.desc().nulls_last(), Lot.kp_deadline.asc().nulls_last(), Deal.id)
    now = datetime.now(UTC)
    items = [S.DealListItem(**_list_item(d, lot, title, now)) for d, lot, title in (await session.execute(stmt)).all()]
    return S.DealList(items=items, total=len(items), min_fit=min_fit)


async def current_quote(session: AsyncSession, deal_id: int) -> Quote | None:
    return await session.scalar(
        select(Quote).where(Quote.deal_id == deal_id, Quote.status != "superseded")
        .order_by(Quote.revision.desc()).limit(1))


async def quote_out(session: AsyncSession, quote: Quote) -> S.QuoteOut:
    lines = (await session.scalars(
        select(QuoteLine).where(QuoteLine.quote_id == quote.id).order_by(QuoteLine.position))).all()
    files = (await session.scalars(select(KpFile).where(KpFile.quote_id == quote.id).order_by(KpFile.kind))).all()
    return S.QuoteOut(
        id=quote.id, revision=quote.revision, status=quote.status, source=quote.source,
        total_ex_vat=quote.total_ex_vat, vat_total=quote.vat_total, total_with_vat=quote.total_with_vat,
        validity_days=quote.validity_days, valid_until=quote.valid_until, created_at=quote.created_at,
        lines=[S.QuoteLineOut(
            position=ln.position, lot_item_id=ln.lot_item_id, offer_id=ln.offer_id, sku=ln.sku, name=ln.name,
            qty=ln.qty, unit=ln.unit, catalog_price=ln.catalog_price, override_price=ln.override_price,
            unit_price=ln.unit_price, vat_mode=ln.vat_mode, vat=ln.vat, line_ex_vat=ln.line_ex_vat,
            line_vat=ln.line_vat, line_total=ln.line_total) for ln in lines],
        files=[S.KpFileOut(kind=f.kind, url=file_url(f.id), size_bytes=f.size_bytes) for f in files],
        refusal=_refusal(quote.note),
    )


def _refusal(note: str | None) -> str | None:
    from mprobot.kp.render import REFUSED

    parts = [p[len(REFUSED):] for p in (note or "").split("; ") if p.startswith(REFUSED)]
    return parts[-1].removeprefix("КП не готово: ") if parts else None


def _alternatives(shortlist) -> list[S.AlternativeOut]:
    out = []
    for alt in shortlist or []:
        if not isinstance(alt, dict) or not alt.get("offer_id"):
            continue
        price = alt.get("price")
        out.append(S.AlternativeOut(offer_id=str(alt["offer_id"]), sku=str(alt.get("sku") or ""),
                                    name=str(alt.get("name") or ""),
                                    price=Decimal(str(price)) if price is not None else None,
                                    score=float(alt.get("score") or 0)))
    return out


async def _items(session: AsyncSession, lot_id: int) -> list[S.ItemOut]:
    rows = (await session.execute(
        select(LotItem, Match, CatalogSku)
        .outerjoin(Match, Match.lot_item_id == LotItem.id)
        .outerjoin(CatalogSku, CatalogSku.offer_id == Match.offer_id)
        .where(LotItem.lot_id == lot_id).order_by(LotItem.position))).all()
    out = []
    for item, match, sku in rows:
        m = None
        if match is not None:
            m = S.MatchOut(
                offer_id=match.offer_id, sku=match.sku, catalog_name=sku.name if sku else None,
                vendor=sku.vendor if sku else None, price=sku.price if sku else None, vat=sku.vat if sku else None,
                price_includes_vat=sku.price_includes_vat if sku else None, url=sku.url if sku else None,
                confidence=float(match.confidence), method=match.method, reason=match.reason,
                needs_check=match.needs_check, alternatives=_alternatives(match.shortlist),
                price_tier_out_of_band=is_tier_match(match.offer_id, match.shortlist))
        out.append(S.ItemOut(id=item.id, position=item.position, name=item.name, qty=item.qty, unit=item.unit,
                             unit_price=item.unit_price, okpd2=item.okpd2, match=m))
    return out


def nmc_ex_vat(nmc: Decimal | None, with_vat: bool | None) -> Decimal | None:
    """НМЦ on the ex-VAT basis; None when the НМЦ or its VAT basis is unknown."""
    if nmc is None or with_vat is None:
        return None
    return (nmc / (1 + VAT_RATE)).quantize(Decimal("0.01")) if with_vat else nmc


def _margin(deal: Deal, lot: Lot) -> S.MarginOut:
    discount = None
    if deal.offer_ex_vat and deal.cost_ex_vat is not None:
        discount = ((1 - deal.cost_ex_vat / deal.offer_ex_vat) * 100).quantize(Decimal("0.01"))
    nmc_ex = nmc_ex_vat(lot.nmc, lot.nmc_with_vat)
    margin_pct = None
    if deal.margin is not None and deal.offer_ex_vat:
        margin_pct = (deal.margin / deal.offer_ex_vat * 100).quantize(Decimal("0.01"))
    return S.MarginOut(offer_ex_vat=deal.offer_ex_vat, discount_pct=discount, cost_ex_vat=deal.cost_ex_vat,
                       margin=deal.margin, margin_pct=margin_pct, nmc_ex_vat=nmc_ex, headroom=deal.headroom)


async def deal_detail(session: AsyncSession, deal_id: int) -> S.DealDetail | None:
    row = (await session.execute(_deal_query().where(Deal.id == deal_id))).first()
    if row is None:
        return None
    deal, lot, title = row
    quote = await current_quote(session, deal.id)
    missing = await kp_readiness(session, deal.id)
    evidence = {k: e for k, v in (lot.evidence or {}).items() if (e := _evidence(v)) is not None}
    docs = [S.DocOut(name=str(d.get("name") or d.get("url")), url=str(d["url"]))
            for d in (lot.docs or []) if isinstance(d, dict) and d.get("url")]
    return S.DealDetail(
        **_list_item(deal, lot, title, datetime.now(UTC)),
        customer_inn=lot.customer_inn, procedure_type=lot.procedure_type, msp_only=lot.msp_only,
        # joined card fields can repeat a part («адрес | адрес»): shown once, older rows included
        payment_text=dedupe_parts(lot.payment_text), contract_text=dedupe_parts(lot.contract_text),
        requirements_text=dedupe_parts(lot.requirements_text), delivery_text=dedupe_parts(lot.delivery_text),
        kp_validity_text=dedupe_parts(lot.kp_validity_text), docs=docs, evidence=evidence,
        hard_checks=_checks(lot.hard_checks, HARD_TITLES, exclusion.waived_codes(lot.raw)),
        items=await _items(session, lot.id), margin_detail=_margin(deal, lot),
        quote=await quote_out(session, quote) if quote else None,
        stage=lot.stage, collected_at=lot.first_seen_at, changed_at=lot.changed_at,
        kp_missing=[S.KpMissingOut(position=m.position, field=m.field, label=m.label, editable=m.editable)
                    for m in missing],
        kp_ready=not missing, kp_notes=[S.KpMissingOut(position=m.position, field=m.field, label=m.label,
                                                       editable=m.editable) for m in await kp_notes(session, deal.id)],
        kp_progress=await kp_progress(session, deal),
        docs_read=await docs_read_out(session, lot), extra_conditions=await extra_conditions_out(session, lot),
    )


async def excluded(session: AsyncSession, category: str | None = None, *, live_only: bool = False) -> S.ExcludedList:
    """Excluded lots by category (archive order), newest first within one; counts are over all of them.
    `live_only` leaves retro replays out (the Excel workbook, which is mailed)."""
    query = select(Lot).where(Lot.stage == "excluded")
    if live_only:
        query = query.where(NOT_RETRO)
    lots = (await session.scalars(query.order_by(Lot.stage_updated_at.desc(), Lot.id.desc()))).all()
    order = {c.key: i for i, c in enumerate(exclusion.CATEGORIES)}
    titles = dict((await session.execute(select(Platform.name, Platform.title))).all())
    items = []
    for x in lots:
        cat = exclusion.category(x.excluded_reason, x.hard_checks)
        items.append(S.ExcludedItem(
            lot_id=x.id, platform=x.platform, platform_title=titles.get(x.platform) or x.platform,
            title=x.title, url=x.url, nmc=x.nmc, kp_deadline=x.kp_deadline,
            reason=x.excluded_reason or "", excluded_at=x.stage_updated_at, category=cat,
            category_label=exclusion.CATEGORY_BY_KEY[cat].label))
    items.sort(key=lambda it: order[it.category])  # stable: the date order holds inside a category
    counts = {c.key: 0 for c in exclusion.CATEGORIES}
    for it in items:
        counts[it.category] += 1
    shown = [it for it in items if category is None or it.category == category]
    return S.ExcludedList(items=shown, total=len(shown), categories=[
        S.ExcludedCategoryOut(key=c.key, label=c.label, count=counts[c.key]) for c in exclusion.CATEGORIES])


SOFTWARE_STAGES = ("classified", "docs_read", "matched", "scored", "kp_ready", "notified", "review")


async def stats(session: AsyncSession, fit_threshold: int, days: int = 30) -> S.Stats:
    since = datetime.now(UTC) - timedelta(days=days)
    # the funnel counts what the robot found live: retro replays (showcase only) stay out, as in the deal list
    scanned = await session.scalar(select(func.count(Lot.id)).where(NOT_RETRO))
    software = await session.scalar(select(func.count(Lot.id)).where(
        NOT_RETRO, or_(Lot.stage.in_(SOFTWARE_STAGES), Lot.id.in_(select(Deal.lot_id)))))
    live = select(Deal).join(Lot, Lot.id == Deal.lot_id).where(Lot.stage != "excluded", NOT_RETRO).subquery()
    qualified = await session.scalar(select(func.count()).select_from(live))
    five = await session.scalar(select(func.count()).select_from(live).where(live.c.met == 5))
    kp = await session.scalar(
        select(func.count(func.distinct(Quote.deal_id))).join(KpFile, KpFile.quote_id == Quote.id)
        .join(Deal, Deal.id == Quote.deal_id).join(Lot, Lot.id == Deal.lot_id).where(NOT_RETRO))
    pipeline = (await session.execute(
        select(Lot.nmc, Lot.nmc_with_vat, Deal.margin).join(Lot, Lot.id == Deal.lot_id)
        .where(Lot.stage != "excluded", NOT_RETRO, func.coalesce(Deal.met, 0) >= fit_threshold))).all()
    value_nmc = sum((v for nmc, vat, _ in pipeline if (v := nmc_ex_vat(nmc, vat)) is not None), Decimal(0))
    vat_unknown = sum(1 for nmc, vat, _ in pipeline if nmc is not None and vat is None)
    value_margin = sum((m for *_, m in pipeline if m is not None), Decimal(0))

    runs = {r.platform: r for r in (await session.execute(
        select(Run.platform, func.count(Run.id).label("runs"), func.coalesce(func.sum(Run.found), 0).label("found"),
               func.coalesce(func.sum(Run.new), 0).label("new"), func.coalesce(func.sum(Run.errors), 0).label("errors"))
        .where(Run.started_at >= since).group_by(Run.platform))).all()}
    deals_per = dict((await session.execute(
        select(Lot.platform, func.count(Deal.id)).join(Deal, Deal.lot_id == Lot.id)
        .where(Lot.stage != "excluded", NOT_RETRO).group_by(Lot.platform))).all())
    platforms = (await session.scalars(select(Platform).order_by(Platform.name))).all()
    per = []
    for p in platforms:
        r = runs.get(p.name)
        per.append(S.PlatformStat(platform=p.name, title=p.title, runs=r.runs if r else 0, found=r.found if r else 0,
                                  new=r.new if r else 0, deals=deals_per.get(p.name, 0),
                                  errors=r.errors if r else 0, last_run_at=p.last_run_at, last_ok_at=p.last_ok_at))
    active = sum(1 for p in platforms if p.enabled)
    calls, cost = (await session.execute(
        select(func.count(LlmCall.id), func.coalesce(func.sum(LlmCall.cost_usd), 0))
        .where(LlmCall.created_at >= since))).one()
    return S.Stats(
        since=since, funnel=S.FunnelOut(scanned=scanned, software=software, qualified=qualified, five_of_five=five,
                                        kp=kp),
        per_platform=per, value_nmc=value_nmc, value_nmc_vat_unknown=vat_unknown, value_margin=value_margin,
        platforms_active=active, hours_saved_per_week=active * HOURS_PER_PLATFORM_WEEK,
        llm_calls=calls, llm_cost_usd=Decimal(cost),
    )


async def platforms(session: AsyncSession) -> list[S.PlatformOut]:
    day_ago = datetime.now(UTC) - timedelta(hours=24)
    totals = {name: (total, recent) for name, total, recent in (await session.execute(
        select(Lot.platform, func.count(Lot.id), func.count(Lot.id).filter(Lot.first_seen_at >= day_ago))
        .where(NOT_RETRO).group_by(Lot.platform))).all()}  # retro replays are not lots the robot found
    last = {}
    newest = select(Run.platform, func.max(Run.started_at).label("at")).group_by(Run.platform).subquery()
    for r in (await session.scalars(select(Run).join(
            newest, (newest.c.platform == Run.platform) & (newest.c.at == Run.started_at)).order_by(Run.id))).all():
        last[r.platform] = S.LastRunOut(status=r.status, started_at=r.started_at, found=r.found, new=r.new,
                                        changed=r.changed, errors=r.errors, duration_ms=r.duration_ms)
    out = []
    # only the sources the robot collects from: disabled ones (login-only, test fixture) stay out of the UI and Excel
    for p in (await session.scalars(select(Platform).where(Platform.enabled).order_by(Platform.name))).all():
        total, recent = totals.get(p.name, (0, 0))
        out.append(S.PlatformOut(name=p.name, title=p.title, transport=p.transport, enabled=p.enabled,
                                 last_run_at=p.last_run_at, last_ok_at=p.last_ok_at, last_error=p.last_error,
                                 lots_total=total, lots_24h=recent, last_run=last.get(p.name)))
    return out
