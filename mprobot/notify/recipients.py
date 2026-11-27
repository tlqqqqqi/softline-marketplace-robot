"""Who gets the report e-mail: the list edited in the web app, else the env RECIPIENT list.

The `settings` row `mail_recipients` wins whenever it exists, even as an empty list (= e-mail off). Read on every
call, so the worker picks up an edit on its next tick without a restart.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.config import Settings
from mprobot.db.models import Setting

KEY = "mail_recipients"


async def effective_recipients(session: AsyncSession, settings: Settings) -> list[str]:
    row = await session.scalar(select(Setting.value).where(Setting.key == KEY))
    if row is None:
        return settings.mail_recipients
    return [str(r) for r in row] if isinstance(row, list) else []
