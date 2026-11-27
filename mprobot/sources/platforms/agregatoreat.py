"""ЕАТ «Берёзка» (agregatoreat.ru): small-volume purchases (44-ФЗ ст.93 ч.1 п.4/5, 223-ФЗ), open JSON API.

Listing: `POST tender-cache-api.agregatoreat.ru/api/TradeLot/list-published-trade-lots`, one window
per search word (`lotStates=[1,2]` = planned + accepting offers, newest first, size 100 - the API
accepts only 10/50/100). Sessions are short (hours), so a window per word is the whole live set;
the cursor {i} rotates the words.

Shield: every cold request gets a JS challenge with HTTP 200 (detected by body). It is solved in
pure Python on the API host itself (`mprobot.sources.shields.eat`): the jar echoes `__js_p_`
back with the computed `__jhash_` and `__jua_`, and the request carries the same browser UA. The
solved retry is answered 307 (a second-layer cookie) and then 200 JSON; 307/400 are retried by the
transport, the shield itself is solved once per window and a second challenge fails the run.

Fields: subject, organizer (full name, INN, KPP), start price (`price`, the whole session),
`isSmp`, delivery address and term, positions with qty/unit/unit price/ОКПД2. Naive API times are
UTC (checked against the card's «по МСК» time). The API carries no VAT flag and no documents.
Lots with `hideDetailsForUnauthorized` keep only their open subject and dates.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from tenacity.wait import wait_base

from mprobot.core.models import LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES
from mprobot.core.text_parts import join_unique
from mprobot.sources.base import BaseSource, ParsedLots, ParseDriftError, SourceDescriptor
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_request_capped
from mprobot.sources.platforms._shared import clean, money, usable_queries
from mprobot.sources.shields.eat import (
    JS_P_COOKIE,
    USER_AGENT,
    EatShieldError,
    get_jhash,
    is_challenge,
    parse_js_p_code,
    shield_cookies,
)

API_HOST = "tender-cache-api.agregatoreat.ru"
SEARCH_URL = f"https://{API_HOST}/api/TradeLot/list-published-trade-lots"
CARD_URL = "https://agregatoreat.ru/purchases/announcement/{id}"
ALLOWLIST = frozenset({API_HOST})
PAGE_SIZE = 100
MAX_BYTES = 20_000_000
ACTIVE_STATES = (1, 2)
# known non-accepting states (review, winner, deal, cancelled, suspended...): skipped, not errors
_SKIP_STATES = frozenset({3, 4, 6, 8, 9, 10, 11, 16, 17, 21, 22, 23, 27, 100})
_HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}

# purchaseTypeId -> law, from the platform's public dictionary (/api/Trade/all-purchase-types)
_LAW_44 = frozenset({"1", "2", "3", "4", "18", "19", "20", "21", "101", "102", "103", "104", "108", "109",
                     "110", "111", "117"})
_LAW_223 = frozenset({"5", "6", "7", "8", "9", "10", "105", "106", "112", "113", "118", "119"})


def _utc(raw: object, field: str) -> datetime | None:
    """Naive API time is UTC; an explicit offset is respected."""
    if not raw:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{field} is not a string: {raw!r}")
    parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    return parsed.replace(tzinfo=UTC) if parsed.utcoffset() is None else parsed


def _decimal(raw: object, field: str) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(f"{field} is not a number: {raw!r}")
    try:
        value = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError(f"unparseable {field} {raw!r}") from exc
    if not value.is_finite() or value < 0:
        raise ValueError(f"{field} out of range: {raw!r}")
    return value


def _procedure_type(row: dict) -> str:
    code = str(row.get("purchaseTypeId") or "")
    if code in _LAW_44:
        return "Закупка малого объёма (44-ФЗ)"
    if code in _LAW_223:
        return "Закупка малого объёма (223-ФЗ)"
    return "Закупка малого объёма"


def _delivery(row: dict) -> tuple[str | None, str | None]:
    """(region, delivery text) from the first delivery address plus the delivery term."""
    region = address = None
    for info in row.get("deliveryInfos") or []:
        place = (info or {}).get("deliveryAddress") or {}
        address = clean(place.get("formattedFullInfo"))
        region = clean(place.get("regionName"))
        if address or region:
            break
    term = None
    if row.get("isDeliveryDateInDays") and isinstance(row.get("deliveryPeriod"), int):
        term = f"срок поставки: {row['deliveryPeriod']} дн."
    elif isinstance(row.get("deliveryDate"), str) and row["deliveryDate"]:
        term = f"поставка до {datetime.fromisoformat(row['deliveryDate'][:10]).strftime('%d.%m.%Y')}"
    text = join_unique((address, term), "; ")
    return region, text


def _items(row: dict) -> tuple[tuple[LotItem, ...], str | None]:
    items: list[LotItem] = []
    notes: list[str] = []
    for raw in row.get("lotItems") or []:
        name = clean(raw.get("name"))
        if not name:
            continue
        qty = None if raw.get("quantityUndefined") else _decimal(raw.get("quantity"), "quantity")
        items.append(LotItem(
            name=name,
            qty=qty,
            unit=clean(raw.get("okeiTitle")),
            unit_price=_decimal(raw.get("unitPrice"), "unitPrice") or None,
            okpd2=clean(raw.get("okpd2Code")),
        ))
        note = clean(raw.get("description"))
        if note and note.strip("-– ") and note not in notes:
            notes.append(note)
    return tuple(items), "\n".join(notes) or None


def _envelope_items(payload: bytes) -> list:
    if is_challenge(payload):
        raise EatShieldError("agregatoreat: got the shield challenge page instead of the API envelope")
    try:
        env = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ParseDriftError("agregatoreat: response is not JSON") from exc
    if not isinstance(env, dict) or "items" not in env or "totalCount" not in env:
        raise ParseDriftError("agregatoreat: response is not the list-published-trade-lots envelope")
    if env.get("isFail"):
        raise ParseDriftError(f"agregatoreat: envelope reports isFail, errors={env.get('errors')!r}")
    items = env["items"]
    if not isinstance(items, list):
        raise ParseDriftError("agregatoreat: items is not a list")
    if not items and isinstance(env["totalCount"], int) and env["totalCount"] > 0:
        raise ParseDriftError(f"agregatoreat: totalCount {env['totalCount']} but empty items")
    return items


class AgregatoreatSource(BaseSource):
    name = "agregatoreat"

    def __init__(self, client: SourceHttpClient | None, *, queries: Sequence[str] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None, wait: wait_base | None = None,
                 jhash: Callable[[int], int] = get_jhash) -> None:
        self.client = client
        self.queries = usable_queries(queries)
        self.limiter = limiter
        self.wait = wait
        self.jhash = jhash

    def request_body(self, query: str) -> dict:
        return {
            "searchText": query, "page": 1, "size": PAGE_SIZE,
            "sort": [{"fieldName": "publishDate", "direction": 2}],
            "isEatOnly": True, "lotStates": list(ACTIVE_STATES),
        }

    async def _post(self, query: str) -> bytes:
        # 307 delivers the shield's second-layer cookie (the jar keeps it, we never follow), 400 is
        # the bare nginx answer while the shield state settles: both are retried by the transport.
        return await retrying_request_capped(
            self.client, "POST", SEARCH_URL, max_bytes=MAX_BYTES, limiter=self.limiter, wait=self.wait,
            attempts=5, retry_statuses=frozenset({307, 400}), json=self.request_body(query), headers=_HEADERS,
        )

    async def _solve_shield(self) -> None:
        jar = getattr(self.client, "cookies", None)
        if jar is None:
            raise EatShieldError("agregatoreat: the client has no cookie jar, the shield cannot be passed")
        code = parse_js_p_code(jar.get(JS_P_COOKIE, domain=API_HOST))
        value = await asyncio.to_thread(self.jhash, code)  # ~0.3 s of CPU: off the event loop
        for name, cookie in shield_cookies(value, USER_AGENT).items():
            jar.set(name, cookie, domain=API_HOST)

    async def _window(self, query: str) -> bytes:
        body = await self._post(query)
        if not is_challenge(body):
            return body
        await self._solve_shield()
        body = await self._post(query)
        if is_challenge(body):
            raise EatShieldError("agregatoreat: shield still challenging after one solve and one retry")
        return body

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        start = int(cursor.get("i", 0)) if cursor else 0
        if not 0 <= start < len(self.queries):
            start = 0
        for page_no, index in enumerate(range(start, len(self.queries)), start=1):
            payload = await self._window(self.queries[index])
            nxt = {"i": index + 1} if index + 1 < len(self.queries) else {"i": 0}
            yield SourcePage(payload=payload, page_number=page_no, next_cursor=nxt, url=SEARCH_URL)

    def parse(self, page: SourcePage) -> ParsedLots:
        return self.parse_rows(_envelope_items(page.payload), self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        hidden = row.get("hideDetailsForUnauthorized") is True
        title = clean(row.get("subject"))
        if hidden and not title:
            return None  # fully hidden (old style): nothing open to show
        state = row.get("lotState")
        if isinstance(state, bool) or not isinstance(state, int):
            raise ValueError(f"no integer lotState: {state!r}")
        if state in _SKIP_STATES:
            return None
        if state not in ACTIVE_STATES:
            raise ValueError(f"unknown lotState {state!r}")
        ext = clean(row.get("id"))
        if not ext:
            raise ValueError("lot has no id")
        if not title:
            raise ValueError(f"lot {ext} has no subject")
        region, delivery = _delivery(row)
        published_raw = row.get("publishDate")
        deadline_raw = row.get("applicationFillingEndDate")
        evidence: dict[str, str] = {}
        if deadline_raw:
            evidence["kp_deadline"] = f"applicationFillingEndDate: {deadline_raw} (UTC)"
        common = dict(
            platform=self.name, external_id=ext, url=CARD_URL.format(id=ext), title=title,
            published_at=_utc(published_raw, "publishDate"),
            kp_deadline=_utc(deadline_raw, "applicationFillingEndDate"),
            procedure_type=_procedure_type(row), delivery_text=delivery,
        )
        if hidden:
            return LotCandidate(**common, raw={"hidden": True, "listing": row}, evidence=evidence)
        if not clean(row.get("tradeNumber")):
            raise ValueError(f"lot {ext} has no tradeNumber")
        organizer = row.get("organizerInfo") or {}
        price = _decimal(row.get("price"), "price")
        nmc = money(price) if price is not None else None
        if row.get("price") is not None:
            evidence["nmc"] = f"price: {row['price']}"
        if isinstance(row.get("isSmp"), bool):
            evidence["msp_only"] = f"isSmp={str(row['isSmp']).lower()}"
        items, notes = _items(row)
        return LotCandidate(
            **common,
            customer_name=clean(organizer.get("fullName")) or clean(organizer.get("name")),
            customer_inn=clean(organizer.get("inn")),
            region=region,
            nmc=nmc,
            currency="RUB" if nmc is not None else None,
            msp_only=row["isSmp"] if isinstance(row.get("isSmp"), bool) else None,
            items=items,
            requirements_text=notes,
            raw={"hidden": False, "trade_number": row.get("tradeNumber"), "kpp": organizer.get("kpp"),
                 "purchase_type_id": row.get("purchaseTypeId"), "lot_state": state, "listing": row},
            evidence=evidence,
        )


DESCRIPTOR = SourceDescriptor(
    id="agregatoreat",
    title="ЕАТ «Берёзка»",
    transport="ru",
    allowlist=ALLOWLIST,
    factory=lambda settings, client: AgregatoreatSource(client, limiter=RateLimiter(1.0)),
    notes="open JSON API per search word; __js_p_ -> __jhash_ shield solved in pure Python on the API host",
)
