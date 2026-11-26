"""Excel export: «Топ», «Все подходящие», «Исключённые», «Площадки» (autofilter, frozen header, hyperlinks)."""

from __future__ import annotations

import io
from decimal import Decimal
from urllib.parse import urlsplit

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.db.models import KpFile
from mprobot.web import schemas as S
from mprobot.web import views

DEAL_HEADER = ["Приоритет", "Соответствие", "Площадка", "Наименование", "Заказчик", "Регион", "НМЦ", "С НДС",
               "Срок подачи КП (UTC)", "Маржа (оценка)", "Запас до НМЦ", "Причина", "Проверка менеджером",
               "Статус КП", "КП", "Ссылка"]
LINK = Font(color="0563C1", underline="single")
FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")  # a cell starting with one of these may run as a formula


def _safe_url(url: str | None) -> str | None:
    """Only http(s) targets become hyperlinks (no javascript:, file:, data: ...)."""
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    return url.strip() if parts.scheme.lower() in ("http", "https") and parts.netloc else None


def _as_text(cell) -> None:
    """Untrusted text is stored as a string cell, never a formula; quotePrefix keeps it text in Excel too."""
    if isinstance(cell.value, str) and cell.value.startswith(FORMULA_LEAD):
        cell.data_type = "s"
        cell.quotePrefix = True


def _num(v: Decimal | None):
    return float(v) if v is not None else None


def _dt(v):
    return v.replace(tzinfo=None) if v is not None else None


def _sheet(wb: Workbook, title: str, header: list[str], rows: list[list], links: dict[int, list]):
    ws = wb.create_sheet(title)
    ws.append(header)
    for c in ws[1]:
        c.font = Font(bold=True)
    for i, row in enumerate(rows, start=2):
        ws.append(row)
        for cell in ws[i]:
            _as_text(cell)
        for col, targets in links.items():
            target = _safe_url(targets[i - 2])
            if target:
                cell = ws.cell(i, col + 1)
                cell.hyperlink = target
                cell.font = LINK
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(header))}{max(1, len(rows) + 1)}"
    for idx, name in enumerate(header, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = max(12, min(60, len(name) + 4))
    return ws


async def _pdf_links(session: AsyncSession, deal_ids: list[int], base: str) -> dict[int, str]:
    out = {}
    for deal_id in deal_ids:
        quote = await views.current_quote(session, deal_id)
        if quote is None:
            continue
        files = {f.kind: f.id for f in (await session.scalars(select(KpFile).where(KpFile.quote_id == quote.id)))}
        fid = files.get("pdf") or files.get("docx")
        if fid:
            out[deal_id] = base + views.file_url(fid)
    return out


def _deal_rows(deals: list[S.DealListItem], kp: dict[int, str]):
    rows, kp_links, src_links = [], [], []
    for d in deals:
        link = kp.get(d.id)
        rows.append([_num(d.priority), f"{d.met}/5" if d.met is not None else None, d.platform_title, d.title,
                     d.customer_name, d.region, _num(d.nmc), {True: "да", False: "нет"}.get(d.nmc_with_vat),
                     _dt(d.kp_deadline), _num(d.margin), _num(d.headroom), d.reason,
                     "да" if d.review_required else "нет", d.kp_status, "скачать" if link else None, "открыть"])
        kp_links.append(link)
        src_links.append(d.url)
    return rows, {DEAL_HEADER.index("КП"): kp_links, DEAL_HEADER.index("Ссылка"): src_links}


async def build_workbook(session: AsyncSession, threshold: int, base_url: str) -> bytes:
    base = base_url.rstrip("/")
    everything = (await views.list_deals(session, min_fit=0)).items
    top = [d for d in everything if (d.met or 0) >= threshold]
    kp = await _pdf_links(session, [d.id for d in everything], base)

    wb = Workbook()
    wb.remove(wb.active)
    for title, deals in (("Топ", top), ("Все подходящие", everything)):
        rows, links = _deal_rows(deals, kp)
        _sheet(wb, title, DEAL_HEADER, rows, links)

    ex = (await views.excluded(session)).items
    _sheet(wb, "Исключённые", ["Площадка", "Наименование", "НМЦ", "Срок подачи КП (UTC)", "Причина", "Исключён (UTC)",
                               "Ссылка"],
           [[x.platform, x.title, _num(x.nmc), _dt(x.kp_deadline), x.reason, _dt(x.excluded_at), "открыть"]
            for x in ex],
           {6: [x.url for x in ex]})

    plats = await views.platforms(session)
    _sheet(wb, "Площадки", ["Площадка", "Название", "Транспорт", "Включена", "Последний запуск (UTC)",
                            "Последний успех (UTC)", "Ошибка", "Лотов всего", "Лотов за 24 ч", "Статус запуска",
                            "Найдено", "Новых", "Ошибок"],
           [[p.name, p.title, p.transport, "да" if p.enabled else "нет", _dt(p.last_run_at), _dt(p.last_ok_at),
             p.last_error, p.lots_total, p.lots_24h, p.last_run.status if p.last_run else None,
             p.last_run.found if p.last_run else None, p.last_run.new if p.last_run else None,
             p.last_run.errors if p.last_run else None] for p in plats], {})
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
