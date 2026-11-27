"""ЕИС (zakupki.gov.ru): «Запросы цен товаров, работ, услуг» - customers asking for price information.

Why this registry and not the notice search: a price request (ст. 22 44-ФЗ) is answered with a КП and
nothing else, which is exactly what the robot produces. Formal procedures (аукцион, конкурс, запрос
котировок) need application documents beyond a КП and are dropped downstream anyway.

Listing: RSS `/epz/pricereq/search/rss.html?searchString=<word>&published=on&proposed=on`, one window
per query word (newest first; `pageNumber` is not honoured by ЕИС RSS feeds, so a word is one request).
The feed carries the number, object name, status, the answer window as dates and «Размещено»; rows
whose answer window certainly closed, or whose name does not mention software, are skipped.

Card (three GETs, one more when the item table is paged):
- `card/common-info.html`: customer, region, the answer deadline «по местному времени» (the zone is
  the customer's region, see `_ru_tz`), payment/delivery/contract terms, contact, the item table
  (КТРУ name + characteristics, code, quantity and unit);
- `card/docs.html`: attachments on `/44fz/filestore/...` (same host);
- `organization/view/info.html?reestrNumber=<code>`: the customer's ИНН, cached per run.
A price request has no НМЦ (the customer is asking for it) and no МСП flag: both stay None.

Card fetches are budgeted per run (`card_budget`): past it `fetch_card` raises CardBudgetExhausted
before any request, the runner keeps the listing lot and retries the card on its refresh cadence.
The ЕИС number is kept in `raw["eis_number"]` for cross-platform dedup later.
zakupki.gov.ru drops datacenter IPs: `gov` transport only. It also blocks an IP for a while after a
burst (403 «подозрительная активность»), so requests go one per 10 s, a run reads `windows_per_run`
words (the cursor resumes the rest next run) and a 403 is raised as RateLimitError.
"""

from __future__ import annotations

import html as html_lib
import re
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from selectolax.lexbor import LexborHTMLParser, LexborNode
from tenacity.wait import wait_base

from mprobot.core.models import Evidence, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES, text_mentions_software
from mprobot.sources.base import (
    BaseSource,
    ParsedLots,
    ParseDriftError,
    RateLimitError,
    SourceDescriptor,
    SourceError,
    TransportError,
)
from mprobot.sources.doc_links import filter_doc_links
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_get_capped
from mprobot.sources.platforms._parsing import BROWSER_UA, MSK, clean, ru_datetime
from mprobot.sources.platforms._ru_tz import utc_offset_hours
from mprobot.sources.platforms._shared import usable_queries

SITE = "https://zakupki.gov.ru"
RSS_URL = f"{SITE}/epz/pricereq/search/rss.html"
CARD_URL = SITE + "/epz/pricereq/card/common-info.html?reestrNumber={n}"
DOCS_URL = SITE + "/epz/pricereq/card/docs.html?reestrNumber={n}"
TRU_URL = f"{SITE}/epz/pricereq/card/pricereq-tru-table.html"
ORG_URL = SITE + "/epz/organization/view/info.html?reestrNumber={code}"
ALLOWLIST = frozenset({"zakupki.gov.ru"})
PROCEDURE_TYPE = "Запрос цен товаров, работ, услуг"
MAX_BYTES = 5 * 1024 * 1024
# ЕИС blocks an IP for «подозрительная активность» after a burst (seen live 2026-11-27 after ~20 requests
# 2-2.5 s apart): one request per 10 s, a few windows and cards per run, the cursor resumes the next run.
REQUEST_RATE = 0.1  # requests per second
WINDOWS_PER_RUN = 6
CARD_BUDGET = 10  # cards per run; each card is 2-4 requests
ITEMS_PAGE_SIZE = 10  # the card renders this many item rows; a full page means more may exist
ITEMS_FETCH_SIZE = 500
_HEADERS = {"User-Agent": BROWSER_UA, "Accept": "text/html,application/xhtml+xml,application/xml"}
_CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}encoded"

ACCEPTING = frozenset({"Размещен", "Подача предложений"})
_CLOSED = frozenset({"Завершен", "Завершён", "Отменен", "Отменён"})
_NONE_TEXT = "Информация отсутствует"
_WESTMOST = timezone(timedelta(hours=2))  # Калининград: a date ends there last

_LABEL_RE = re.compile(r"<strong>\s*([^<]+?):\s*</strong>\s*(.*?)(?=<strong>|<br\s*/?>|$)", re.S)
_NUMBER_RE = re.compile(r"[?&]reestrNumber=(\d+)")
_ORG_RE = re.compile(r"[?&]organizationCode=(\d+)")
_QTY_RE = re.compile(r"^([\d\s.,]+)\s*(.*)$")
_EXT_RE = re.compile(r"/type/([a-z0-9]{2,5})\.svg$")
_DATE_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})$")
_LOCAL_DT_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2})$")

_F_CUSTOMER = "Наименование организации, осуществляющей размещение запроса цен"
_F_REGION = "Субъект РФ организации, разместившей запрос цен"
_F_UNTIL = "Дата и время окончания предоставления ценовой информации (по местному времени)"
_F_FROM = "Дата и время начала предоставления ценовой информации (по местному времени)"
_F_PAYMENT = "Порядок оплаты"
_F_DELIVERY = "Требования к порядку поставки товаров, выполнению работ, оказанию услуг"
_F_CONTRACT = "Основные условия исполнения контракта, заключаемого по результатам закупки"
_F_REQUIREMENTS = (
    "Размер обеспечения исполнения контракта",
    "Требования к гарантийному сроку товара, работы, услуги и (или) объему предоставления гарантий их качества",
    "Сведения, определяющие идентичность или однородность товара, работы, услуги",
)
_F_SOFTWARE_NAME = "Наименование программного обеспечения"


class CardBudgetExhausted(SourceError):
    """This run already read `card_budget` cards; the card is retried on a later run."""


def _strip(fragment: str) -> str:
    return clean(re.sub(r"<[^>]+>", " ", fragment)) or ""


def _value(text: str | None) -> str | None:
    """Card text -> None for empty and «Информация отсутствует»."""
    text = clean(text)
    return None if text is None or text == _NONE_TEXT else text


# --- RSS -------------------------------------------------------------------------------------------------------


def rss_params(query: str) -> dict[str, str]:
    return {"searchString": query, "morphology": "on", "published": "on", "proposed": "on",
            "sortBy": "BY_MODIFY_DATE", "sortDirection": "false"}


def rss_rows(payload: bytes) -> list[dict]:
    """RSS envelope -> [{number, link, pub_date, labels}]; anything but <rss><channel> is drift."""
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ParseDriftError(f"eis: RSS is not UTF-8: {exc}") from exc
    lowered = text.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:  # stdlib XML has no entity-expansion guard
        raise ParseDriftError("eis: RSS carries a DOCTYPE/ENTITY declaration")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ParseDriftError(f"eis: RSS does not parse: {exc}") from exc
    if root.tag != "rss" or root.find("channel") is None:
        raise ParseDriftError(f"eis: not an RSS channel (root {root.tag!r})")
    rows = []
    for item in root.iter("item"):
        body = item.findtext(_CONTENT_NS) or item.findtext("description") or ""
        # labels before «Найденный результат» are the search parameters, not the row
        body = body.split("Найденный результат", 1)[-1]
        labels = {_strip(k): _strip(v) for k, v in _LABEL_RE.findall(body)}
        rows.append({"link": (item.findtext("link") or "").strip(), "pub_date": item.findtext("pubDate"),
                     "labels": labels})
    return rows


def _closed_before(date_text: str | None, now: datetime) -> bool:
    """True when the answer window's last date is over everywhere in Russia."""
    m = _DATE_RE.match(date_text or "")
    if not m:
        return False
    d, mo, y = map(int, m.groups())
    return now >= datetime(y, mo, d, tzinfo=_WESTMOST) + timedelta(days=1)


# --- card ------------------------------------------------------------------------------------------------------


def _fields(tree: LexborHTMLParser) -> dict[str, str]:
    """{section title: section text}, first occurrence wins (some titles repeat in sub-blocks)."""
    out: dict[str, str] = {}
    for section in tree.css("section.blockInfo__section"):
        title = section.css_first("span.section__title")
        info = section.css_first("span.section__info")
        if title is not None and info is not None:
            key = clean(title.text())
            if key:
                out.setdefault(key, clean(info.text(separator=" ")) or "")
    return out


def _section_info(tree: LexborHTMLParser, title: str) -> LexborNode | None:
    for section in tree.css("section.blockInfo__section"):
        node = section.css_first("span.section__title")
        if node is not None and clean(node.text()) == title:
            return section.css_first("span.section__info")
    return None


def _item_rows(tree: LexborHTMLParser) -> list[dict]:
    """Item table rows: name, characteristics, КТРУ/ОКПД2 code, quantity, unit."""
    scope = tree.css_first("#pricereqTruTable") or tree
    rows = []
    for tr in scope.css("tr"):
        cells = tr.css("td")
        if len(cells) < 3:
            continue
        base = clean(cells[0].text(deep=False)) or ""
        chars: dict[str, str] = {}
        for title in cells[0].css("span.tableBlock__resultTitle"):
            node = title.next
            while node is not None and node.tag != "span":
                node = node.next
            key = (clean(title.text()) or "").rstrip(":").strip()
            if key and node is not None:
                chars.setdefault(key, clean(node.text()) or "")
        qty_text = clean(cells[2].text()) or ""
        m = _QTY_RE.match(qty_text)
        rows.append({"name": base, "chars": chars, "ktru": clean(cells[1].text()) or "",
                     "qty": m.group(1).strip() if m else "", "unit": (m.group(2).strip() if m else "") or None})
    return rows


def _qty(text: str) -> Decimal | None:
    raw = re.sub(r"\s", "", text).replace(",", ".")
    try:
        return Decimal(raw) if raw else None
    except InvalidOperation:
        return None


def _lot_items(rows: list[dict]) -> tuple[LotItem, ...]:
    items = []
    for row in rows:
        name = row["name"]
        software = row["chars"].get(_F_SOFTWARE_NAME)
        if software:
            name = f"{name}: {software}" if name else software
        if not name:
            continue
        code = row["ktru"].split("-", 1)[0] or None
        items.append(LotItem(name=name, qty=_qty(row["qty"]), unit=row["unit"], okpd2=code))
    return tuple(items)


def _doc_links(docs_html: str) -> list[tuple[str, str]]:
    tree = LexborHTMLParser(docs_html or "<html></html>")
    out: dict[str, str] = {}
    for a in tree.css("a[href]"):
        href = a.attributes.get("href") or ""
        if "/filestore/" not in href or "download" not in href or href in out:
            continue
        name = clean(a.attributes.get("title")) or clean(a.text()) or "document"
        img = a.css_first("img")
        m = _EXT_RE.search((img.attributes.get("src") or "") if img is not None else "")
        if m and not re.search(r"\.[A-Za-z0-9]{2,5}$", name):
            name = f"{name}.{m.group(1)}"
        out[href] = name
    return [(name, href) for href, name in out.items()]


def org_inn(org_html: str) -> str | None:
    node = _section_info(LexborHTMLParser(org_html), "ИНН")
    inn = clean(node.text()) if node is not None else None
    return inn if inn and inn.isdigit() and len(inn) in (10, 12) else None


def card_org_code(card_html: str) -> str | None:
    node = _section_info(LexborHTMLParser(card_html), _F_CUSTOMER)
    link = node.css_first("a[href]") if node is not None else None
    m = _ORG_RE.search(link.attributes.get("href") or "") if link is not None else None
    return m.group(1) if m else None


def card_item_count(card_html: str) -> int:
    return len(_item_rows(LexborHTMLParser(card_html)))


def _local_deadline(text: str | None, region: str | None) -> tuple[datetime | None, int | None]:
    m = _LOCAL_DT_RE.match(text or "")
    hours = utc_offset_hours(region)
    if not m or hours is None:
        return None, hours
    d, mo, y, h, mi = map(int, m.groups())
    return datetime(y, mo, d, h, mi, tzinfo=timezone(timedelta(hours=hours))).astimezone(UTC), hours


def enrich(lot: LotCandidate, card_html: str, docs_html: str, *, tru_html: str | None = None,
           org_html: str | None = None, org_error: str | None = None) -> LotCandidate:
    """Pure: merge the card, its docs tab, the paged item table and the org page into the listing lot."""
    tree = LexborHTMLParser(card_html)
    f = _fields(tree)
    if _F_CUSTOMER not in f and _F_REGION not in f:
        raise ParseDriftError(f"eis card {lot.external_id}: no price-request landmarks")
    url = lot.url
    evidence = dict(lot.evidence)
    changes: dict = {}

    def ev(key: str, quote: str, at: str = url) -> None:
        evidence[key] = Evidence(quote=quote[:500], source="card", url=at)

    if customer := _value(f.get(_F_CUSTOMER)):
        changes["customer_name"] = customer
        ev("customer_name", f"{_F_CUSTOMER}: {customer}")
    region = _value(f.get(_F_REGION))
    if region:
        changes["region"] = region
        ev("region", f"{_F_REGION}: {region}")
    until = _value(f.get(_F_UNTIL))
    deadline, hours = _local_deadline(until, region)
    if deadline is not None:
        changes["kp_deadline"] = deadline
        ev("kp_deadline", f"{_F_UNTIL}: {until} ({region}, UTC+{hours})")
    for key, label in (("payment_text", _F_PAYMENT), ("delivery_text", _F_DELIVERY),
                       ("contract_text", _F_CONTRACT)):
        if value := _value(f.get(label)):
            changes[key] = value
            ev(key, f"{label}: {value}")
    requirements = [f"{label}: {value}" for label in _F_REQUIREMENTS if (value := _value(f.get(label)))]
    if requirements:
        changes["requirements_text"] = "; ".join(requirements)
        ev("requirements_text", changes["requirements_text"])

    rows = _item_rows(tree)
    if tru_html:
        paged = _item_rows(LexborHTMLParser(tru_html))
        if paged:
            rows = paged
    items = _lot_items(rows)
    if items:
        changes["items"] = items
        ev("items", "; ".join(f"{i.name} x {i.qty} {i.unit or ''}".strip() for i in items))

    docs, dropped = filter_doc_links(_doc_links(docs_html), DOCS_URL.format(n=lot.external_id), ALLOWLIST)
    changes["docs"] = docs
    if dropped:
        ev("docs", "отброшены ссылки вне площадки: " + ", ".join(d["url"] for d in dropped))

    org_code = card_org_code(card_html)
    if org_html and (inn := org_inn(org_html)):
        changes["customer_inn"] = inn
        ev("customer_inn", f"ИНН: {inn}", ORG_URL.format(code=org_code) if org_code else url)

    card = {
        "fields": f, "items": rows, "org_code": org_code, "answer_from": _value(f.get(_F_FROM)),
        "answer_until": until,
        "contact": {"person": _value(f.get("Ответственное должностное лицо, осуществляющее сбор ценовой информации "
                                          "(фамилия, инициалы)")),
                    "email": _value(f.get("Адрес электронной почты")),
                    "phone": _value(f.get("Номер контактного телефона")),
                    "place": _value(f.get("Место предоставления ценовой информации"))},
    }
    if org_error:
        card["org_error"] = org_error
    raw = {**lot.raw, "card": card}
    if dropped:
        raw["dropped_docs"] = dropped
    return replace(lot, raw=raw, evidence=evidence, **changes)


# --- plugin ----------------------------------------------------------------------------------------------------


class EisSource(BaseSource):
    name = "eis"
    supports_card = True

    def __init__(self, client: SourceHttpClient | None, *, queries: Sequence[str] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None, wait: wait_base | None = None,
                 card_budget: int = CARD_BUDGET, items_page_size: int = ITEMS_PAGE_SIZE,
                 windows_per_run: int = WINDOWS_PER_RUN, now: Callable[[], datetime] | None = None) -> None:
        self.client = client
        self.windows_per_run = max(windows_per_run, 1)
        self.queries = usable_queries(queries)
        self.limiter = limiter
        self.wait = wait
        self.card_budget = card_budget
        self.items_page_size = items_page_size
        self.now = now or (lambda: datetime.now(UTC))
        self.cards_read = 0
        self._inn: dict[str, tuple[str | None, str | None]] = {}  # org code -> (org html, error)

    async def _get(self, url: str, **kwargs) -> bytes:
        if self.client is None:
            raise RuntimeError("eis: no HTTP client")
        try:
            return await retrying_get_capped(self.client, url, max_bytes=MAX_BYTES, limiter=self.limiter,
                                             wait=self.wait, headers=_HEADERS, **kwargs)
        except TransportError as exc:
            # ЕИС answers a burst with 403 «подозрительная активность» and blocks the IP for a while:
            # that is a rate limit (stop this run, keep the cursor), not a broken page
            if str(exc).endswith("-> 403"):
                raise RateLimitError(f"eis: 403, IP temporarily blocked by ЕИС anti-bot: {exc}") from exc
            raise

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        """One RSS window per query word, at most `windows_per_run` words per run; cursor {"i": next word},
        wrapping to 0 after the last."""
        start = int((cursor or {}).get("i", 0))
        if not 0 <= start < len(self.queries):
            start = 0
        stop = min(start + self.windows_per_run, len(self.queries))
        for number, index in enumerate(range(start, stop), start=1):
            query = self.queries[index]
            payload = await self._get(RSS_URL, params=rss_params(query))
            nxt = {"i": index + 1} if index + 1 < len(self.queries) else {"i": 0}
            yield SourcePage(payload=payload, page_number=number, next_cursor=nxt,
                             url=f"{RSS_URL}?searchString={query}")

    def parse(self, page: SourcePage) -> ParsedLots:
        return self.parse_rows(rss_rows(page.payload), self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        labels = row["labels"]
        status = labels.get("Статус")
        if status in _CLOSED:
            return None
        if status not in ACCEPTING:
            raise ValueError(f"unknown status {status!r}")
        m = _NUMBER_RE.search(row["link"])
        if not m:
            raise ValueError(f"no reestrNumber in link {row['link']!r}")
        number = m.group(1)
        title = labels.get("Наименование объекта закупки")
        if not title:
            raise ValueError(f"price request {number} has no object name")
        if not text_mentions_software(title):
            return None
        until = labels.get("Дата окончания предоставления ценовой информации")
        if _closed_before(until, self.now()):
            return None
        evidence = {"title": Evidence(quote=f"Наименование объекта закупки: {title}")}
        if until:
            evidence["kp_deadline_date"] = Evidence(quote=f"Дата окончания предоставления ценовой информации: {until}")
        return LotCandidate(
            platform=self.name,
            external_id=number,
            url=CARD_URL.format(n=number),
            title=html_lib.unescape(title),
            published_at=ru_datetime(labels.get("Размещено"), MSK),
            procedure_type=PROCEDURE_TYPE,
            raw={"kind": "pricereq", "eis_number": number, "status": status, "labels": labels,
                 "pub_date": row["pub_date"], "link": row["link"]},
            evidence=evidence,
        )

    async def _org(self, code: str) -> tuple[str | None, str | None]:
        if code not in self._inn:
            try:
                self._inn[code] = ((await self._get(ORG_URL.format(code=code))).decode("utf-8", "replace"), None)
            except RateLimitError:
                raise
            except SourceError as exc:
                self._inn[code] = (None, f"{type(exc).__name__}: {exc}"[:300])
        return self._inn[code]

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        if self.cards_read >= self.card_budget:
            raise CardBudgetExhausted(f"eis: card budget {self.card_budget} spent this run")
        self.cards_read += 1
        n = lot.external_id
        card_html = (await self._get(CARD_URL.format(n=n))).decode("utf-8", "replace")
        docs_html = (await self._get(DOCS_URL.format(n=n))).decode("utf-8", "replace")
        tru_html = None
        if card_item_count(card_html) >= self.items_page_size:
            tru_html = (await self._get(TRU_URL, params={"reestrNumber": n, "page": 1,
                                                         "pageSize": ITEMS_FETCH_SIZE})).decode("utf-8", "replace")
        org_html = org_error = None
        if code := card_org_code(card_html):
            org_html, org_error = await self._org(code)
        return enrich(lot, card_html, docs_html, tru_html=tru_html, org_html=org_html, org_error=org_error)


DESCRIPTOR = SourceDescriptor(
    id="eis",
    title="ЕИС - запросы цен товаров, работ, услуг",
    transport="gov",
    allowlist=ALLOWLIST,
    factory=lambda settings, client: EisSource(client, limiter=RateLimiter(REQUEST_RATE)),
    schedule_minutes=90,
    notes="pricereq RSS per query word (newest window); card+docs+org pages, card budget per run",
)
