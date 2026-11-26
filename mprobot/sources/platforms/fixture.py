"""Offline fixture platform: reads a JSON page of lots from disk. Used by tests and the exit test.

Disabled by default, so a production worker never collects it unless switched on.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from mprobot.core.models import DocRef, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.sources.base import BaseSource, ParsedLots, SourceDescriptor

DEFAULT_PATH = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "fixture" / "page1.json"


def _dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def _dt(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


class FixtureSource(BaseSource):
    name = "fixture"

    def __init__(self, path: Path = DEFAULT_PATH) -> None:
        self.path = Path(path)

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        payload = self.path.read_bytes()
        page_no = json.loads(payload).get("page", 1)
        yield SourcePage(payload=payload, page_number=page_no, next_cursor={"page": page_no},
                         url=self.path.as_uri())

    def parse(self, page: SourcePage) -> ParsedLots:
        data = json.loads(page.payload)
        return self.parse_rows(data["lots"], self._lot)

    def _lot(self, row: dict) -> LotCandidate:
        customer = row.get("customer") or {}
        evidence = {}
        if row.get("nmc") is not None:
            evidence["nmc"] = f"НМЦ: {row['nmc']}"
        if row.get("payment"):
            evidence["payment_text"] = row["payment"]
        return LotCandidate(
            platform=self.name,
            external_id=row["id"],
            url=row["url"],
            title=row["title"],
            customer_name=customer.get("name"),
            customer_inn=customer.get("inn"),
            region=row.get("region"),
            nmc=_dec(row.get("nmc")),
            nmc_with_vat=row.get("nmc_with_vat"),
            currency=row.get("currency"),
            published_at=_dt(row.get("published_at")),
            kp_deadline=_dt(row.get("kp_deadline")),
            procedure_type=row.get("procedure"),
            msp_only=row.get("msp_only"),
            items=[
                LotItem(
                    name=item["name"],
                    qty=_dec(item.get("qty")),
                    unit=item.get("unit"),
                    unit_price=_dec(item.get("unit_price")),
                    okpd2=item.get("okpd2"),
                )
                for item in row.get("items", [])
            ],
            payment_text=row.get("payment"),
            contract_text=row.get("contract"),
            delivery_text=row.get("delivery"),
            kp_validity_text=row.get("kp_validity"),
            docs=[DocRef(name=d["name"], url=d["url"]) for d in row.get("docs", [])],
            raw=row,
            evidence=evidence,
        )


DESCRIPTOR = SourceDescriptor(
    id="fixture",
    title="Тестовая площадка (fixture)",
    transport="direct",
    allowlist=frozenset(),
    factory=lambda settings, client: FixtureSource(),
    enabled_by_default=False,
    notes="offline JSON page for tests and the exit test",
)
