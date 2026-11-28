"""Runtime settings in the `settings` table (key -> jsonb), with defaults from config.

Keys: fit_threshold (int), default_discount_pct (str decimal), vendor_discounts ({vendor: str}),
weights ({criteria, margin, urgency}: str decimals; spec default 0.5 / 0.35 / 0.15),
mail_recipients ([e-mail]; when the row exists it replaces env RECIPIENT, [] = e-mail off).
mail_from / mail_configured are read-only views of the SMTP config; the SMTP key is never exposed.
notify (see `mprobot.notify.prefs`) is merged field by field in the database on save (`prefs.merge`);
telegram_chat_id (str) overrides env TELEGRAM_CHAT_ID ("" = back to env); telegram_configured is read-only.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.db.models import Setting
from mprobot.notify import prefs, recipients
from mprobot.notify.mail import sender, transport_ready
from mprobot.web.schemas import SettingsIn, SettingsOut, WeightsOut

DEFAULT_WEIGHTS = {"criteria": "0.5", "margin": "0.35", "urgency": "0.15"}
KEYS = ("fit_threshold", "default_discount_pct", "vendor_discounts", "weights", recipients.KEY, prefs.CHAT_KEY)


async def load(session: AsyncSession, config) -> SettingsOut:
    rows = {r.key: r.value for r in (await session.scalars(select(Setting).where(Setting.key.in_(KEYS)))).all()}
    weights = {**DEFAULT_WEIGHTS, **(rows.get("weights") or {})}
    return SettingsOut(
        fit_threshold=int(rows.get("fit_threshold", config.fit_threshold)),
        default_discount_pct=Decimal(str(rows.get("default_discount_pct", config.default_vendor_discount_pct))),
        vendor_discounts={k: Decimal(str(v)) for k, v in (rows.get("vendor_discounts") or {}).items()},
        weights=WeightsOut(**{k: Decimal(str(v)) for k, v in weights.items() if k in DEFAULT_WEIGHTS}),
        mail_recipients=await recipients.effective_recipients(session, config),
        mail_from=sender(config) if transport_ready(config) else config.mail_from,
        mail_configured=transport_ready(config),
        notify=await prefs.stored(session),
        telegram_configured=(await prefs.with_chat(session, config)).telegram_enabled,
        telegram_chat_id=(await prefs.with_chat(session, config)).telegram_chat_id,
    )


async def save(session: AsyncSession, patch: SettingsIn) -> None:
    values = patch.model_dump(mode="json", exclude_none=True, exclude={"notify"})
    if patch.notify is not None:
        await prefs.merge(session, patch.notify)  # atomic jsonb merge of the fields sent
    for key, value in values.items():
        stmt = insert(Setting).values(key=key, value=value)
        stmt = stmt.on_conflict_do_update(index_elements=[Setting.key], set_={"value": value, "updated_at": func.now()})
        await session.execute(stmt)
