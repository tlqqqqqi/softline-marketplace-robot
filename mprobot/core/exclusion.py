"""Why a lot was excluded (the archive's categories) and the manager's «вернуть в сделки» override.

Category: from the failed hard checks in `lots.hard_checks` (H1..H5, first fail in code order wins; a fail the
manager waived, listed in `_manual`, is skipped: a restored lot excluded later by another check files under that
check), else from the words of `lots.excluded_reason` (older rows, seeded rows), else «Другое». A reason that
starts with «Убрано вручную» is the manager's own removal (`dismiss_lot`,
`lots.raw["manual_dismiss"] = {by, at, reason, note}`) and wins over everything.

Override: `lots.raw["manual_restore"] = {by, at, reason, codes}`. `codes` are the hard checks the manager waived;
the prefilter, hardfilter and score handlers read them through `waived_codes` and do not exclude on those fails
(the fail stays visible as «возвращено вручную»). The lot goes back to the stage that re-runs its scoring.
Restoring a manual removal drops `manual_dismiss` and waives no new code (only the earlier waivers stay).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.core import stages
from mprobot.core.score import FAIL, HARD_CODES
from mprobot.db.models import Analysis, Deal, Lot, LotItem, Match

RESTORE_KEY = "manual_restore"
DISMISS_KEY = "manual_dismiss"
MANUAL_PREFIX = "Убрано вручную"
DISMISS_REASONS = {"not_ours": "Не наш профиль", "no_time": "Не успеваем", "unprofitable": "Невыгодно",
                   "other": "Другое"}


@dataclass(frozen=True)
class Category:
    key: str
    label: str
    code: str | None  # the hard check behind it
    pattern: re.Pattern | None  # words of excluded_reason


CATEGORIES: tuple[Category, ...] = (
    Category("nmc", "НМЦ больше лимита", "H2", re.compile(r"НМЦ|лимит", re.I)),
    Category("deadline", "Дедлайн / не успеваем", "H5", re.compile(r"дедлайн|срок подачи|не успева", re.I)),
    Category("not_software", "Не ПО", "H1", re.compile(r"не\s+ПО\b")),
    Category("tender", "Конкурс, не КП", "H3", re.compile(r"конкурс|сверх КП", re.I)),
    Category("msp", "Только МСП", "H4", re.compile(r"МСП")),
    Category("manual", "Убрано вручную", None, None),  # «Убрать в архив» on the deal page (`dismiss_lot`)
    Category("other", "Другое", None, None),
)
CATEGORY_BY_KEY = {c.key: c for c in CATEGORIES}
_BY_CODE = {c.code: c.key for c in CATEGORIES if c.code}
# reason words checked in this order: «не ПО» first (an ОКПД2 list can mention anything after it)
_TEXT_ORDER = ("not_software", "msp", "tender", "nmc", "deadline")


def _state(v: Any) -> str | None:
    return v.get("state") if isinstance(v, dict) else v


def failed_codes(hard_checks: dict | None) -> list[str]:
    hc = hard_checks or {}
    return [k for k in HARD_CODES if _state(hc.get(k)) == FAIL]


def _manual(hard_checks: dict | None) -> set[str]:
    codes = (hard_checks or {}).get("_manual")
    return set(codes) if isinstance(codes, list) else set()


def category(reason: str | None, hard_checks: dict | None) -> str:
    """The archive category key of an excluded lot: a manual removal first (its lot may carry waived fails), then
    the first fail the manager did not waive (`_manual`)."""
    if (reason or "").startswith(MANUAL_PREFIX):
        return "manual"
    waived = _manual(hard_checks)
    for code in failed_codes(hard_checks):
        if code not in waived:
            return _BY_CODE[code]
    text = reason or ""
    for key in _TEXT_ORDER:
        if CATEGORY_BY_KEY[key].pattern.search(text):
            return key
    return "other"


def waived_codes(raw: dict | None) -> frozenset[str]:
    """Hard checks a manager overrode for this lot."""
    mr = (raw or {}).get(RESTORE_KEY)
    codes = mr.get("codes") if isinstance(mr, dict) else None
    return frozenset(c for c in codes if c in HARD_CODES) if isinstance(codes, list) else frozenset()


async def _restart_stage(session: AsyncSession, lot: Lot) -> str:
    """The stage that re-runs scoring: matched (score) when items were matched; docs_read (hardfilter, match,
    score) when the lot got past classification; collected (the whole pipeline) when it fell at the prefilter."""
    matched = await session.scalar(
        select(func.count(Match.id)).join(LotItem, LotItem.id == Match.lot_item_id).where(LotItem.lot_id == lot.id))
    if matched:
        return stages.MATCHED
    analysed = await session.scalar(select(func.count(Analysis.id)).where(
        Analysis.lot_id == lot.id, Analysis.task.in_(("classify", "read_docs")),
        Analysis.lot_hash == lot.content_hash))
    return stages.DOCS_READ if analysed else stages.COLLECTED


async def restore_lot(session: AsyncSession, lot: Lot, *, by: str, now: datetime | None = None) -> bool:
    """Return an excluded lot to the pipeline with its failed hard checks waived. False (no change) when the lot
    is not excluded. The caller holds the lot lock and commits."""
    if lot.stage != stages.EXCLUDED:
        return False
    now = now or datetime.now(UTC)
    cat_key = category(lot.excluded_reason, lot.hard_checks)
    codes = [] if cat_key == "manual" else failed_codes(lot.hard_checks)  # undoing a removal waives nothing new
    if not codes:
        cat = CATEGORY_BY_KEY[cat_key]
        codes = [cat.code] if cat.code else []
    codes = sorted(set(codes) | waived_codes(lot.raw))
    raw = {k: v for k, v in (lot.raw or {}).items() if k != DISMISS_KEY}
    lot.raw = {**raw, RESTORE_KEY: {"by": by, "at": now.isoformat(), "reason": lot.excluded_reason, "codes": codes}}
    lot.stage = await _restart_stage(session, lot)
    lot.excluded_reason = None
    lot.stage_updated_at = now
    lot.stage_error = None
    lot.stage_attempts = 0
    return True


def dismissed_reason(raw: dict | None) -> str | None:
    """The archive reason of a lot the manager removed by hand (None = not removed). The prefilter re-excludes
    with it when a new card version sends the lot through the pipeline again."""
    md = (raw or {}).get(DISMISS_KEY)
    if not isinstance(md, dict):
        return None
    label = DISMISS_REASONS.get(md.get("reason"), DISMISS_REASONS["other"])
    note = md.get("note") if isinstance(md.get("note"), str) and md.get("note") else None
    return f"{MANUAL_PREFIX}: {label}" + (f" - {note}" if note else "")


async def dismiss_lot(session: AsyncSession, lot: Lot, *, by: str, reason: str, note: str | None,
                      now: datetime | None = None) -> bool:
    """«Убрать в архив»: the lot goes to the archive under «Убрано вручную» with the manager's reason; its deal
    row stays (quotes, КП files) but is neutralised, as a hard exclusion does. `restore_lot` undoes it.
    False (no change) when the lot is already excluded. The caller holds the lot lock and commits."""
    if lot.stage == stages.EXCLUDED:
        return False
    if reason not in DISMISS_REASONS:
        raise ValueError(f"unknown dismiss reason {reason!r}")
    now = now or datetime.now(UTC)
    note = (note or "").strip() or None
    lot.raw = {**(lot.raw or {}), DISMISS_KEY: {"by": by, "at": now.isoformat(), "reason": reason, "note": note}}
    text = dismissed_reason(lot.raw)
    deal = (await session.execute(select(Deal).where(Deal.lot_id == lot.id))).scalar_one_or_none()
    if deal is not None:
        deal.met = None
        deal.priority = None
        deal.review_required = False
        deal.reason = f"исключено: {text}"
        deal.lot_hash = lot.content_hash
        deal.updated_at = now
    lot.excluded_reason = text
    lot.stage = stages.EXCLUDED
    lot.stage_updated_at = now
    lot.stage_error = None
    lot.stage_attempts = 0
    return True
