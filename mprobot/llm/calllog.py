"""Every LLM attempt (success, failure, fallback) becomes one `llm_calls` row.

`DbCallLog` writes in its OWN short transaction, so a failed call is logged even when the caller's
transaction rolls back. Feeds the cost-per-request file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

from sqlalchemy.ext.asyncio import async_sessionmaker

from mprobot.db.models import LlmCall


@dataclass
class LlmCallRecord:
    stage: str
    model: str
    ok: bool
    task: str | None = None
    lot_id: int | None = None
    resolved_model: str | None = None
    effort: str | None = None
    attempt: int = 1
    is_fallback: bool = False
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: Decimal | None = None
    latency_ms: int | None = None
    error: str | None = None


class CallLog(Protocol):
    async def record(self, rec: LlmCallRecord) -> int | None: ...


@dataclass
class MemoryCallLog:
    records: list[LlmCallRecord] = field(default_factory=list)

    async def record(self, rec: LlmCallRecord) -> int | None:
        self.records.append(rec)
        return len(self.records)


class DbCallLog:
    def __init__(self, session_factory: async_sessionmaker) -> None:
        self._sf = session_factory

    async def record(self, rec: LlmCallRecord) -> int | None:
        async with self._sf() as session, session.begin():
            row = LlmCall(
                lot_id=rec.lot_id, stage=rec.stage, task=rec.task, model=rec.model,
                resolved_model=rec.resolved_model, effort=rec.effort, attempt=rec.attempt,
                is_fallback=rec.is_fallback, tokens_in=rec.tokens_in, tokens_out=rec.tokens_out,
                cost_usd=rec.cost_usd, latency_ms=rec.latency_ms, ok=rec.ok,
                error=(rec.error or None) and rec.error[:2000],
            )
            session.add(row)
            await session.flush()
            return row.id
