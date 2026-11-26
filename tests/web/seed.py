"""Seed helper for API tests: two platforms, a 5/5 deal with a quote and files, a 3/5 deal,
an excluded lot and a bare collected lot."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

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

NOW = datetime.now(UTC).replace(microsecond=0)


@dataclass
class Seeded:
    top_deal: int
    mid_deal: int
    top_lot: int
    excluded_lot: int
    quote_id: int
    line_ids: list[int]
    docx_file: int
    pdf_file: int


def _lot(platform: str, ext: str, title: str, **kw) -> Lot:
    return Lot(platform=platform, external_id=ext, url=f"https://{platform}.example/lots/{ext}", title=title,
               content_hash=ext.ljust(64, "0"), **kw)


def _write_files(data_dir: Path) -> None:
    (data_dir / "kp").mkdir(parents=True, exist_ok=True)
    (data_dir / "kp" / "1.docx").write_bytes(b"DOCX-BYTES")
    (data_dir / "kp" / "1.pdf").write_bytes(b"%PDF-1.4 fake")


async def seed(session_factory, data_dir: Path) -> Seeded:
    async with session_factory() as s:
        s.add_all([
            Platform(name="fixture", title="Тестовая площадка", transport="direct", last_run_at=NOW,
                     last_ok_at=NOW),
            Platform(name="other", title="Вторая площадка", transport="gov", last_run_at=NOW,
                     last_error="timeout"),
        ])
        await s.flush()
        s.add_all([
            Run(platform="fixture", started_at=NOW - timedelta(hours=1), finished_at=NOW, status="ok", found=10,
                new=4, errors=0, duration_ms=1200),
            Run(platform="other", started_at=NOW - timedelta(hours=1), status="partial", found=5, new=2,
                errors=3, duration_ms=900),
        ])
        top = _lot("fixture", "FX-1", "Поставка лицензий Kaspersky Endpoint Security", customer_name="ООО «Пример»",
                   customer_inn="7701234567", region="г. Москва", nmc=Decimal("184500.00"), nmc_with_vat=True,
                   currency="RUB", kp_deadline=NOW + timedelta(days=5), stage="kp_ready",
                   payment_text="Оплата 7 р.д.",
                   evidence={"nmc": {"quote": "НМЦ: 184500.00", "source": "listing",
                                     "url": "https://fixture.example/lots/FX-1"}},
                   docs=[{"name": "ТЗ.docx", "url": "https://fixture.example/files/tz.docx"}],
                   hard_checks={"H1": "pass", "H2": "pass", "H3": "pass", "H4": "pass", "H5": "pass"})
        mid = _lot("other", "OT-1", "Права на использование Astra Linux", customer_name="АО «Завод»",
                   nmc=Decimal("90000.00"), nmc_with_vat=False, kp_deadline=NOW + timedelta(days=2),
                   stage="scored", hard_checks={"H1": "pass", "H2": "pass", "H3": "unknown"})
        excluded = _lot("other", "OT-2", "Конкурс на поставку серверов", stage="excluded",
                        excluded_reason="H1: не ПО")
        bare = _lot("fixture", "FX-2", "Канцтовары")
        s.add_all([top, mid, excluded, bare])
        await s.flush()
        i1 = LotItem(lot_id=top.id, position=0, name="Kaspersky EDR 50 узлов", qty=Decimal("50"), unit="шт")
        i2 = LotItem(lot_id=top.id, position=1, name="Kaspersky KSC", qty=Decimal("1"), unit="шт")
        s.add_all([i1, i2, LotItem(lot_id=mid.id, position=0, name="Astra Linux SE", qty=Decimal("10"))])
        s.add_all([
            CatalogSku(offer_id="140181", sku="KL4867RAQFR", sku_norm="KL4867RAQFR", vendor="Kaspersky",
                       name="Kaspersky EDR 50-99 Node 1 year", price=Decimal("3150.00"), vat=Decimal("0"),
                       price_includes_vat=True, url="https://store.example/kes"),
        ])
        await s.flush()
        s.add_all([
            Match(lot_item_id=i1.id, offer_id="140181", sku="KL4867RAQFR", confidence=Decimal("0.93"),
                  method="llm", reason="совпадает", needs_check=False,
                  shortlist=[{"offer_id": "140182", "sku": "KL4867RAQFS", "name": "Base", "price": "4380.00",
                              "score": 0.71}]),
            Match(lot_item_id=i2.id, offer_id=None, sku=None, confidence=Decimal("0"), method="fallback",
                  needs_check=True),
        ])
        d1 = Deal(lot_id=top.id, met=5, priority=Decimal("0.8125"), margin=Decimal("23625.00"),
                  headroom=Decimal("27000.00"), offer_ex_vat=Decimal("157500.00"), cost_ex_vat=Decimal("133875.00"),
                  reason="Всё сходится", kp_status="ready",
                  criteria={f"C{n}": {"state": "pass", "why": "ok", "evidence": "цитата"} for n in range(1, 6)})
        d2 = Deal(lot_id=mid.id, met=3, priority=Decimal("0.5000"), margin=Decimal("9000.00"), reason="так себе",
                  review_required=True, criteria={"C1": {"state": "fail", "why": "предоплата"}})
        s.add_all([d1, d2])
        await s.flush()
        q = Quote(deal_id=d1.id, revision=1, status="issued", source="auto", lot_hash=top.content_hash,
                  total_ex_vat=Decimal("157500.00"), vat_total=Decimal("0.00"), total_with_vat=Decimal("157500.00"),
                  validity_days=30, valid_until=date(2030, 4, 1))
        s.add(q)
        await s.flush()
        l1 = QuoteLine(quote_id=q.id, position=0, lot_item_id=i1.id, offer_id="140181", sku="KL4867RAQFR",
                       name="Kaspersky EDR", qty=Decimal("50"), unit="шт", catalog_price=Decimal("3150.00"),
                       vat=Decimal("0"), vat_mode="exempt", unit_price=Decimal("3150.00"),
                       line_ex_vat=Decimal("157500.00"), line_vat=Decimal("0"), line_total=Decimal("157500.00"))
        s.add(l1)
        _write_files(data_dir)
        f1 = KpFile(quote_id=q.id, kind="docx", path="kp/1.docx", sha256="0" * 64, size_bytes=10)
        f2 = KpFile(quote_id=q.id, kind="pdf", path="kp/1.pdf", sha256="1" * 64, size_bytes=13)
        s.add_all([f1, f2, LlmCall(lot_id=top.id, stage="classify", model="m", ok=True, cost_usd=Decimal("0.0012"))])
        await s.commit()
        return Seeded(top_deal=d1.id, mid_deal=d2.id, top_lot=top.id, excluded_lot=excluded.id, quote_id=q.id,
                      line_ids=[l1.id], docx_file=f1.id, pdf_file=f2.id)
