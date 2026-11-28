"""СберB2B need card (helper of utp_sbast, not a plugin: the registry skips `_` modules).

`GET https://sberb2b.ru/needs/<uuid|number>` (anonymous, RU egress) answers HTML whose markup carries the whole
need as HTML-escaped JSON in a Vue prop (`:need="{...}"`): customer with ИНН, НМЦ (`need_condition.total_price`,
the sum of prices with VAT), the КП deadline (`send_kp_until_at`), payment (`condition_payment.
string_representation`), interaction (`interaction_type`: contract = «по договору», invoice = «по счету»),
deliveries, attachments, law (`budget_regulation` fl223 / fl44) and status. The positions come from a JSON API:
`GET /request/api/<need_condition.id>/get-from-description-goods-items/customer?page=N&limit=20`
(c_description, c_count, c_unitName, c_priceWithTax, c_tax, c_priceWithoutTax, c_okpd2Code).

Drift tolerant: a missing or odd key is None (unknown), never a crash; only a page without the need JSON at all
is a ParseDriftError. Deterministic terms read from the card (payment, contract form, КП-only, delivery term,
ТЗ complexity) go to `raw["card_facts"]`; the score stage lays them over the LLM facts.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urljoin, urlsplit

from mprobot.core.models import DocRef, Evidence, LotCandidate, LotItem
from mprobot.core.text_parts import join_unique
from mprobot.sources.base import ParseDriftError
from mprobot.sources.platforms._shared import MSK

BASE = "https://sberb2b.ru"
HOST = "sberb2b.ru"
NEED_URL = BASE + "/needs/{ident}"
GOODS_URL = BASE + "/request/api/{nc}/get-from-description-goods-items/customer"
GOODS_LIMIT = 20
GOODS_MAX_PAGES = 20  # 400 rows; a longer list is marked raw['goods_incomplete']
_IDENT_RE = re.compile(r"^(\d{1,12}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
_ATTR_RE = re.compile(r'\s:?need="([^"]+)"')
_LAWS = {"fl223": "223-ФЗ", "fl44": "44-ФЗ"}
_INVOICE = frozenset({"invoice", "bill", "account", "score", "check"})
_CONTRACT = frozenset({"contract", "agreement"})
_PREPAY_RE = re.compile(r"предоплат\w*(?:\s+в\s+размере\s+(\d+(?:[.,]\d+)?)\s*%)?", re.IGNORECASE)
_POSTPAY_RE = re.compile(
    r"постоплат\w*[^.;]*?в\s+течени[еи]\s+(\d+)\s+(?:рабоч\w*|календарн\w*|банковск\w*)?\s*(?:дн|сут)",
    re.IGNORECASE)
_INN_RE = re.compile(r"^\d{10}(\d{2})?$")


def valid_ident(ident: str) -> str:
    """A need number or uuid, else ValueError (it becomes a URL path)."""
    ident = str(ident).strip().lower()
    if not _IDENT_RE.match(ident):
        raise ValueError(f"not a СберB2B need number or uuid: {ident!r}")
    return ident


def need_from_html(payload: bytes) -> dict:
    """The need JSON embedded in the card markup."""
    text = payload.decode("utf-8", errors="replace")
    for match in _ATTR_RE.finditer(text):
        try:
            data = json.loads(html.unescape(match.group(1)))
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("id") and ("need_condition" in data or "customer" in data):
            return data
    raise ParseDriftError("sberb2b: card has no embedded need JSON")


def goods_page(payload: Any) -> tuple[list[dict], int]:
    """(goods rows, page length) of one goods API answer ({"success": true, "data": {"goods": [...]}}). The page
    length counts every entry, non-objects (null) included, so a page with a null is never taken for a short page."""
    data = payload.get("data") if isinstance(payload, dict) else None
    goods = data.get("goods") if isinstance(data, dict) else None
    if not isinstance(goods, list):
        raise ParseDriftError("sberb2b: goods answer has no data.goods list")
    return [g for g in goods if isinstance(g, dict)], len(goods)


def goods_from_json(payload: Any) -> list[dict]:
    """Goods rows of one goods API answer (non-object entries dropped)."""
    return goods_page(payload)[0]


def goods_total(payload: Any) -> int | None:
    data = payload.get("data") if isinstance(payload, dict) else None
    total = data.get("total") if isinstance(data, dict) else None
    return total if isinstance(total, int) and not isinstance(total, bool) else None


# ---------------------------------------------------------------- small readers


def _d(node: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _s(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value or None


def _num(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = Decimal(str(value).replace(",", ".").replace(" ", ""))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


def _positive(value: Any) -> Decimal | None:
    out = _num(value)
    return out if out is not None and out > 0 else None


def _dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else parsed.replace(tzinfo=MSK)


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


# ---------------------------------------------------------------- terms


def parse_payment(text: str | None) -> tuple[str | None, int | None]:
    """(payment_type prepay|postpay|mixed|None, days to pay after delivery or None)."""
    if not text:
        return None, None
    post = _POSTPAY_RE.search(text)
    days = int(post.group(1)) if post else None
    pre = _PREPAY_RE.search(text)
    if pre:
        pct = _num(pre.group(1)) if pre.group(1) else Decimal(100)
        if pct is not None and pct >= 100 and not post:
            return "prepay", None
        return "mixed", days
    if re.search(r"постоплат", text, re.IGNORECASE):
        return "postpay", days
    return None, None


def parse_interaction(kind: Any, interaction_files: list) -> tuple[str | None, str | None]:
    """(contract text, contract_format). «По договору» is a customer form only when the customer attached it;
    without the file the deal is signed on the platform's standard СберB2B contract template, which counts like a
    supplier template (pass)."""
    kind = kind.strip().lower() if isinstance(kind, str) else None
    if kind in _INVOICE:
        return "по счету", "invoice_only"
    if kind in _CONTRACT:
        return "по договору", "customer_template" if interaction_files else "supplier_template"
    return (f"взаимодействие: {kind}" if kind else None), None


def _delivery(nc: dict) -> tuple[str | None, int | None]:
    parts: list[str] = []
    days: int | None = None
    address = _s(nc.get("builded_string_from_deliveries"))
    for d in _list(nc.get("condition_deliveries")):
        if not isinstance(d, dict):
            continue
        where = _s(d.get("builded_string")) or address
        when = None
        if d.get("timing_type") == "relative" and isinstance(d.get("days_to"), int):
            word = {"working": "рабочих", "calendar": "календарных"}.get(d.get("relative_days_type"), "")
            span = d["days_to"] if d.get("days_from") in (None, d["days_to"]) else f"{d['days_from']}-{d['days_to']}"
            when = f"в течение {span} {word} дней".replace("  ", " ")
            days = d["days_to"] if days is None else min(days, d["days_to"])
        elif _s(d.get("date")):
            window = "-".join(x for x in (_s(d.get("time_from")), _s(d.get("time_to"))) if x)
            when = f"{d['date'].strip()}{' ' + window if window else ''}"
        parts.append(", ".join(x for x in (where, when) if x))
    if not parts and address:
        parts.append(address)
    kind = _s(nc.get("delivery_type"))
    text = join_unique(parts, "; ") or ""
    if kind == "pickup":
        text = f"самовывоз: {text}" if text else "самовывоз"
    return text or None, days


def _file_ref(f: Any) -> DocRef | None:
    if not isinstance(f, dict):
        return None
    name = next((_s(f.get(k)) for k in ("original_name", "name", "file_name", "title", "filename") if _s(f.get(k))),
                None)
    link = next((f.get(k) for k in ("url", "link", "download_url", "path", "src") if _s(f.get(k))), None)
    if not name or not link:
        return None
    url = urljoin(BASE + "/", link.strip())
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or parts.username or parts.port or not (host == HOST or host.endswith("." + HOST)):
        return None
    return DocRef(name=name, url=url)


def _items(goods: list[dict] | None, need: dict) -> tuple[list[LotItem], list[dict], int]:
    """(items, goods notes, rows skipped for want of a name: the list is then not the whole purchase)."""
    items: list[LotItem] = []
    notes: list[dict] = []
    nameless = 0
    for g in goods or []:
        name = _s(g.get("c_description")) or _s(g.get("c_comment"))
        if not name:
            nameless += 1
            continue
        with_vat = _positive(g.get("c_priceWithTax"))
        items.append(LotItem(name=name, qty=_positive(g.get("c_count")), unit=_s(g.get("c_unitName")),
                             unit_price=with_vat, okpd2=_s(g.get("c_okpd2Code"))))
        notes.append({"name": name, "price_with_vat": None if with_vat is None else str(with_vat),
                      "price_without_vat": None if _num(g.get("c_priceWithoutTax")) is None
                      else str(_num(g.get("c_priceWithoutTax"))),
                      "vat": None if _num(g.get("c_tax")) is None else str(_num(g.get("c_tax"))),
                      "okpd2_name": _s(g.get("c_okpd2Name"))})
    if not items:  # no goods answer: one line from the need itself
        nc = need.get("need_condition") if isinstance(need.get("need_condition"), dict) else {}
        name = _s(nc.get("comment")) or _s(need.get("name"))
        if name and nc.get("total_count") is not None:
            items.append(LotItem(name=name, qty=_positive(nc.get("total_count"))))
    return items, notes, nameless


def card_conditions(nc: dict) -> dict[str, dict]:
    """The «Дополнительные условия» chips the need card states (`mprobot.core.deal_flags`): pickup means no
    delivery in the price (delivery_type pickup; «delivery» only says the supplier delivers, not who pays: left to
    the documents), customer terms only (allowed_customer_condition_only) and additional requirements
    (has_additional_requirements + its text). A flag the card does not carry is left out."""
    out: dict[str, dict] = {}
    if _s(nc.get("delivery_type")) == "pickup":
        out["delivery_included"] = {"value": False, "quote": "способ получения: самовывоз"}
    only = nc.get("allowed_customer_condition_only")
    if isinstance(only, bool):
        out["no_counter_terms"] = {"value": only, "quote": "только условия заказчика" if only
                                   else "встречные условия поставщика допускаются"}
    extra = nc.get("has_additional_requirements")
    if isinstance(extra, bool):
        text = _s(nc.get("additional_requirements"))
        out["extra_requirements"] = {"value": extra, "quote": (text[:500] if text else "дополнительные требования")
                                     if extra else "дополнительных требований нет"}
    return out


MSP_KEYS = ("is_smp", "isSmp", "is_msp", "msp_only", "only_smp", "smp_only")


def card_msp_only(need: dict) -> bool | None:
    """A structured МСП-only flag on the need or its condition (True wins); None when the card says nothing.
    The captured cards (2026-11) carry none; the keys are the ones other feeds of the same platform use."""
    nc = need.get("need_condition") if isinstance(need.get("need_condition"), dict) else {}
    values = [v for src in (need, nc) for k in MSP_KEYS if isinstance(v := src.get(k), bool)]
    return True if True in values else (False if values else None)


def lot_from_need(need: dict, goods: list[dict] | None, *, platform: str) -> LotCandidate:
    """A LotCandidate from the need JSON (+ goods rows, None = the goods API was not read)."""
    ext = _s(need.get("id"))
    if not ext:
        raise ParseDriftError("sberb2b: need has no id")
    url = NEED_URL.format(ident=ext)
    nc = need.get("need_condition") if isinstance(need.get("need_condition"), dict) else {}
    customer = need.get("customer") if isinstance(need.get("customer"), dict) else {}
    inn = _s(customer.get("inn"))
    inn = inn if inn and _INN_RE.match(inn) else None
    nmc = None if need.get("without_start_price") is True else _positive(nc.get("total_price"))
    law = _LAWS.get(need.get("budget_regulation")) if isinstance(need.get("budget_regulation"), str) else None
    payment = _s(_d(nc, "condition_payment", "string_representation"))
    pay_comment = _s(_d(nc, "condition_payment", "comment"))
    payment_text = join_unique((payment, pay_comment), "; ")
    interaction_files = [f for f in _list(nc.get("interaction_files")) if f]
    contract_text, contract_format = parse_interaction(nc.get("interaction_type"), interaction_files)
    if contract_text and _s(nc.get("interaction_comment")):
        contract_text = f"{contract_text}; {_s(nc.get('interaction_comment'))}"
    delivery_text, delivery_days = _delivery(nc)
    validity = _dt(nc.get("offer_limitation_validity_from_datetime"))
    kp_validity_text = f"КП действует не ранее чем до {validity.astimezone(MSK):%d.%m.%Y}" if validity else None
    extra = _s(nc.get("additional_requirements"))
    requirements_text = join_unique((_s(nc.get("comment")), extra), "; ")
    docs = [d for f in [*_list(nc.get("attachments_files")), *interaction_files] if (d := _file_ref(f))]
    items, goods_notes, nameless = _items(goods, need)
    deadline = _dt(need.get("send_kp_until_at"))
    pay_type, pay_days = parse_payment(payment)
    auction = need.get("is_auction") is True or bool(need.get("auction"))
    simple_tz = (not docs and not extra and nc.get("has_additional_requirements") is False and bool(items)
                 and all(i.qty is not None for i in items))
    facts = {
        "payment_type": pay_type, "payment_days": pay_days, "contract_format": contract_format,
        "kp_only": False if auction else (True if need.get("is_auction") is False else None),
        "delivery_days": delivery_days, "tz_complexity": "simple" if simple_tz else None,
    }
    evidence: dict[str, Evidence] = {}

    def ev(name: str, quote: str | None) -> None:
        if quote:
            evidence[name] = Evidence(quote=quote[:500], source="card", url=url)

    ev("payment_text", payment_text)
    ev("contract_text", contract_text)
    ev("customer_inn", f"ИНН {inn}" if inn else None)
    ev("nmc", f"Начальная цена: {nc.get('total_price')} руб. (сумма цен с НДС)" if nmc is not None else None)
    ev("kp_deadline", f"Срок приема КП: {need.get('send_kp_until_at')}" if deadline else None)
    ev("delivery_text", delivery_text)
    ev("kp_validity_text", kp_validity_text)
    ev("procedure_type", f"budget_regulation: {need.get('budget_regulation')}" if law else None)
    ev("items", "; ".join(f"{i.name[:120]} x {i.qty} {i.unit or ''}".strip() for i in items) if items else None)
    if facts["kp_only"] is not None:
        ev("kp_only", "запрос коммерческих предложений СберB2B" + (", аукцион" if auction else ", не аукцион"))
    if facts["tz_complexity"]:
        ev("requirements_text", f"ТЗ = позиции карточки: {len(items)} поз., доп. требований и файлов нет")
    categories = [_s(c.get("name")) for c in _list(need.get("categories")) if isinstance(c, dict) and _s(c.get("name"))]
    raw = {
        "feed": "sberb2b", "feed_title": "СберB2B", "number": need.get("number"), "card_status": need.get("status"),
        "public_status": need.get("public_request_status"), "state": need.get("state"), "law": law,
        "need_condition_id": nc.get("id"), "categories": categories, "goods": goods_notes,
        "card_facts": facts, "card_conditions": card_conditions(nc),
    }
    if nameless:  # a row we cannot name is still a row of the purchase: scoring sends the lot to the manager
        raw["goods_incomplete"] = True
        evidence["goods_incomplete"] = Evidence(
            quote=f"Позиции прочитаны не полностью: {nameless} поз. без наименования", source="card", url=url)
    msp_only = card_msp_only(need)
    if msp_only is not None:
        raw["is_smp"] = msp_only
    return LotCandidate(
        platform=platform, external_id=ext, url=url, title=_s(need.get("name")) or _s(nc.get("comment")) or ext,
        customer_name=_s(customer.get("short_name")), customer_inn=inn, region=None,
        nmc=nmc, nmc_with_vat=True if nmc is not None else None, currency="RUB" if nmc is not None else None,
        published_at=_dt(need.get("created_at")), kp_deadline=deadline,
        procedure_type="СберB2B: " + ", ".join(x for x in ("запрос КП", law) if x),
        items=tuple(items), payment_text=payment_text, contract_text=contract_text,
        requirements_text=requirements_text, delivery_text=delivery_text, kp_validity_text=kp_validity_text,
        docs=tuple(docs), raw=raw, evidence=evidence, msp_only=msp_only,
    )
