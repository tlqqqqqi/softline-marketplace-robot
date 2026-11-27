"""Progress of a requested КП build, for the deal page pie.

No table or column of its own: the pending job writes one row per deal in the existing key -> jsonb
`settings` table (`kp_progress:<deal id>`), each in a short transaction of its own, so the API sees
every step while the build transaction is still open (the quote and deal rows are locked by it). The row
names the request it belongs to (the deal's `updated_at` when the job picked it up); a pending deal
whose row belongs to an older request is still «queued».

Steps and percentages: queued 5, picked up 15 («подбор позиций»), lines priced 40 («расчёт цены»),
DOCX rendered 75 («формирование DOCX»), PDF converted 95 («PDF»), issued 100.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.db.models import Deal, Setting

log = logging.getLogger(__name__)

PREFIX = "kp_progress:"
STEPS = {"picking": (15, "подбор позиций"), "priced": (40, "расчёт цены"),
         "docx": (75, "формирование DOCX"), "pdf": (95, "PDF")}
QUEUED = {"state": "queued", "pct": 5, "step": "в очереди"}
READY = {"state": "ready", "pct": 100, "step": "готово"}
FAILED_STEP = "не выпущено"


def key(deal_id: int) -> str:
    return f"{PREFIX}{deal_id}"


def _stamp(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class Reporter:
    """Writes one deal's build progress; never raises (a lost progress row only costs the pie)."""

    def __init__(self, session_factory: async_sessionmaker | None, deal_id: int):
        self.sf, self.deal_id = session_factory, deal_id
        self.request: str | None = None
        self.pct = QUEUED["pct"]

    def start(self, request: datetime | None) -> None:
        self.request = _stamp(request)

    async def step(self, name: str) -> None:
        pct, step = STEPS[name]
        await self._write({"state": "building", "pct": pct, "step": step})

    async def finish(self, status: str) -> None:
        if status == "ready":
            await self._write(dict(READY))
        elif status in ("failed", "error"):
            await self._write({"state": "failed", "pct": self.pct, "step": FAILED_STEP})

    async def _write(self, value: dict) -> None:
        if self.sf is None:
            return
        self.pct = value["pct"]
        value = {**value, "request": self.request}
        try:
            async with self.sf() as session, session.begin():
                stmt = insert(Setting).values(key=key(self.deal_id), value=value)
                await session.execute(stmt.on_conflict_do_update(
                    index_elements=[Setting.key], set_={"value": value, "updated_at": func.now()}))
        except Exception:  # noqa: BLE001
            log.warning("deal %s: КП progress not recorded", self.deal_id, exc_info=True)


def _public(value: dict) -> dict:
    return {"state": value["state"], "pct": int(value["pct"]), "step": value["step"]}


async def kp_progress(session: AsyncSession, deal: Deal) -> dict | None:
    """{state: queued|building|ready|failed, pct, step} for a requested build; None when none was requested."""
    row = await session.get(Setting, key(deal.id))
    value = row.value if row is not None and isinstance(row.value, dict) else None
    if deal.kp_status == "pending":
        if value and value.get("state") == "building" and value.get("request") == _stamp(deal.updated_at):
            return _public(value)
        return dict(QUEUED)
    if value is None:
        return None
    if deal.kp_status == "ready":
        return dict(READY)
    if deal.kp_status == "failed":
        return {"state": "failed", "pct": int(value.get("pct") or 0), "step": FAILED_STEP}
    return None
