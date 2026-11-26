"""Platforms we know about but cannot collect from: listed so the UI shows them and why.

Reasons come from the 2026-11-27 platform recon. `upsert_inactive` writes them into `platforms`
with enabled=false and the reason in `last_error`; ids that have a real plugin (pass the loaded
descriptor ids as `skip_ids`) are left alone, so a lane that later builds one wins.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.db.models import Platform


@dataclass(frozen=True)
class InactivePlatform:
    id: str
    title: str
    url: str
    reason: str


INACTIVE: tuple[InactivePlatform, ...] = (
    InactivePlatform("rts_tender", "РТС-тендер", "https://www.rts-tender.ru/",
                     "JS-защита Anti-DDoS (503) на каждой странице, нужен браузер"),
    InactivePlatform("rts_tender_poisk", "РТС-тендер, поиск", "https://www.rts-tender.ru/poisk",
                     "JS-защита Anti-DDoS (503), поиск подписывается скриптом страницы"),
    InactivePlatform("rts_market", "РТС-маркет", "https://market.rts-tender.ru/",
                     "JS-защита Anti-DDoS (503), API отвечает 400/403 без браузерной сессии"),
    InactivePlatform("utp_sbast", "Сбербанк-АСТ УТП", "https://utp.sberbank-ast.ru/",
                     "недоступна с нашего IP (TCP-зависание), нужен российский IP"),
    InactivePlatform("sberb2b", "СберB2B", "https://sberb2b.ru/",
                     "недоступна с нашего IP, детали заявок только после входа"),
    InactivePlatform("tenderpro", "Tender.Pro", "https://www.tender.pro/",
                     "JS proof-of-work (503) на каждой странице, цен нет"),
    InactivePlatform("zakupki360", "Закупки360", "https://zakupki360.ru/",
                     "JS-стена, robots.txt запрещает поиск; агрегатор, ~80% зеркала ЕИС"),
    InactivePlatform("agregatoreat", "ЕАТ «Берёзка»", "https://agregatoreat.ru/",
                     "каждый ответ - JS-челлендж, решать его запрещено правилами"),
    InactivePlatform("uptrade", "Uptrade", "https://uptrade.ru/",
                     "закупки закрыты, поставщиков подбирают по каталогу после входа"),
    InactivePlatform("maksmart", "Максмарт", "https://maksmart.ru/",
                     "потребности только после входа (API отвечает 403)"),
    InactivePlatform("industrial_market", "Industrial.Market", "https://industrial.market/",
                     "заявки только аккредитованным поставщикам, SmartCaptcha"),
    InactivePlatform("vesna", "ВЕСНА.Маркет", "https://vesna.market/",
                     "инструмент закупщика, ленты для поставщиков нет"),
    InactivePlatform("cpp", "ЦПП", "https://xn--o1aat.xn--p1acf/",
                     "реестр только после входа по УКЭП (API отвечает 401)"),
)


async def upsert_inactive(session: AsyncSession, skip_ids: Iterable[str] = ()) -> list[str]:
    """Insert or refresh every inactive platform as enabled=false; returns the ids written."""
    skip = set(skip_ids)
    existing = {
        p.name: p for p in (await session.execute(
            select(Platform).where(Platform.name.in_([i.id for i in INACTIVE])))).scalars()
    }
    written = []
    for item in INACTIVE:
        if item.id in skip:
            continue
        row = existing.get(item.id)
        if row is None:
            row = Platform(name=item.id, title=item.title, transport="direct", cursor={})
            session.add(row)
        row.title = item.title
        row.enabled = False
        row.last_error = f"неактивна: {item.reason}"
        written.append(item.id)
    await session.flush()
    return written
