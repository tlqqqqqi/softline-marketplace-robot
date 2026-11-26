"""Runtime settings in the `settings` table (key -> jsonb), with defaults from config.

Keys: fit_threshold (int), default_discount_pct (str decimal), vendor_discounts ({vendor: str}),
weights ({criteria, margin, urgency}: str decimals; spec default 0.5 / 0.35 / 0.15).
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.db.models import Setting
from mprobot.web.schemas import SettingsIn, SettingsOut, WeightsOut

DEFAULT_WEIGHTS = {"criteria": "0.5", "margin": "0.35", "urgency": "0.15"}
KEYS = ("fit_threshold", "default_discount_pct", "vendor_discounts", "weights")


async def load(session: AsyncSession, config) -> SettingsOut:
    rows = {r.key: r.value for r in (await session.scalars(select(Setting).where(Setting.key.in_(KEYS)))).all()}
    weights = {**DEFAULT_WEIGHTS, **(rows.get("weights") or {})}
    return SettingsOut(
        fit_threshold=int(rows.get("fit_threshold", config.fit_threshold)),
        default_discount_pct=Decimal(str(rows.get("default_discount_pct", config.default_vendor_discount_pct))),
        vendor_discounts={k: Decimal(str(v)) for k, v in (rows.get("vendor_discounts") or {}).items()},
        weights=WeightsOut(**{k: Decimal(str(v)) for k, v in weights.items() if k in DEFAULT_WEIGHTS}),
    )


async def save(session: AsyncSession, patch: SettingsIn) -> None:
    for key, value in patch.model_dump(mode="json", exclude_none=True).items():
        stmt = insert(Setting).values(key=key, value=value)
        stmt = stmt.on_conflict_do_update(index_elements=[Setting.key], set_={"value": value, "updated_at": func.now()})
        await session.execute(stmt)
