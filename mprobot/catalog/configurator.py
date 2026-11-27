"""Targeted fetch of configurator-truncated families from the store's public JSON endpoints.

Family pages embed only the default configurator selection. Two public endpoints return the rest, both plain
anonymous requests (no token, no cookie, no captcha), exactly as the page's own script sends them:

* "simple" configurator (Dr.Web Desktop Security Suite, PRO32 Endpoint Security*, Kaspersky KES cloud/
  Standard/Advanced): `GET /family/getSimpleConfigurerProductCollection/?filter[<group>][]=<value>&...
  &family_id=<id>` -> `result.products` (same records as `familyFilteredProducts`). We walk every
  combination of one value per filter group (from the page's `<form id="drweb-configurer-filters">`).
* "wizard" configurator (Astra Linux Special Edition, no embedded offers): `POST /family/getConfiguratorResult/`
  form `family_id=<id>&filter_id=<group>&filter[<value>]=on` -> `models[].licenses`. We send the empty
  selection, then every single value, then pairs of values from different groups, until the family's
  offerCount is reached or the request budget runs out.

Polite: one rate limiter (1 request/s) for the whole run, total cap 1500 requests (never exceeded; a family
whose share is zero is skipped). A refusal (401/403/429, or a non-JSON block/captcha page) stops the whole
run; we never retry with other headers or solve anything.
Prices and VAT are parsed as Decimal (never through binary floats) and written as decimal strings.
Output: `crawl/catalog_configurator.jsonl`, same schema as `crawl/catalog.jsonl`; the loader takes both. The
file is written to a temp file and renamed over the output only when the run is complete (no refusal, no
transport error, every family attempted); otherwise the last complete output stays and the partial result is
left next to it as `<out>.partial`.

CLI: `uv run python -m mprobot.catalog.configurator [--families crawl/families.jsonl] [--raw crawl/raw/families]
[--out crawl/catalog_configurator.jsonl] [--max-requests 1500]`
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import html as htmlmod
import itertools
import json
import logging
import math
import os
import re
import sys
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from mprobot.catalog.load import read_jsonl
from mprobot.sources.http import RateLimiter, make_direct_client

log = logging.getLogger(__name__)

BASE = "https://store.softline.ru"
COLLECTION_URL = f"{BASE}/family/getSimpleConfigurerProductCollection/"
RESULT_URL = f"{BASE}/family/getConfiguratorResult/"
ROOT = Path(__file__).resolve().parents[2]
MAX_REQUESTS = 1500
_HEADERS = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}

_FRONT_CONFIG = "window.temporaryFrontConfig = "
_FILTER_INPUT = re.compile(r'<input[^>]*name="filter\[(\d+)\]\[\]"[^>]*>')
_VALUE = re.compile(r'value="([^"]*)"')
_VAT_LABEL = re.compile(r"НДС\s*(\d{1,2})\s*%")
_WORD = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+")


@dataclass
class ConfiguratorFamily:
    row: dict  # the families.jsonl record
    family_id: int
    kind: str  # 'simple' | 'wizard'
    groups: dict[str, list[str]] = field(default_factory=dict)  # simple: filter group -> values

    @property
    def offer_count(self) -> int | None:
        return self.row.get("offer_count")


def _front_config(page: str) -> dict:
    i = page.find(_FRONT_CONFIG)
    if i < 0:
        return {}
    obj, _ = json.JSONDecoder().raw_decode(page[i + len(_FRONT_CONFIG):])
    return obj


def discover_family(fam: dict, raw_dir: Path) -> ConfiguratorFamily:
    page = gzip.decompress((Path(raw_dir) / fam["source_file"]).read_bytes()).decode("utf-8", "replace")
    cfg = _front_config(page)
    family_id = int(cfg["familyId"])
    groups: dict[str, list[str]] = {}
    for m in _FILTER_INPUT.finditer(page):
        v = _VALUE.search(m.group(0))
        if v and v.group(1) not in groups.setdefault(m.group(1), []):
            groups[m.group(1)].append(v.group(1))
    kind = "wizard" if "getConfiguratorResult" in json.dumps(cfg.get("urls", {})) and not groups else "simple"
    return ConfiguratorFamily(row=fam, family_id=family_id, kind=kind, groups=groups)


def simple_filter_sets(fam: ConfiguratorFamily) -> list[dict[str, str]]:
    keys = list(fam.groups)
    return [dict(zip(keys, combo, strict=True)) for combo in itertools.product(*(fam.groups[k] for k in keys))]


# --- row mapping (schema of crawl/catalog.jsonl) ---------------------------------------------------------

def _dec(v) -> Decimal | None:
    """Money / VAT as an exact Decimal (JSON is parsed with parse_float=Decimal)."""
    if v in (None, "", "null") or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v).replace(" ", "").replace("\xa0", "").replace(",", "."))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _num(v) -> int | None:
    """Quantities and days: integers only."""
    d = _dec(v)
    if d is None or d != d.to_integral_value():
        return None
    return int(d)


def _vat_fraction(v) -> Decimal | None:
    d = _dec(v)
    if d is None:
        return None
    return d / 100 if d > 1 else d


def _words(s: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(s or "") if len(w) >= 3 or w.isdigit()}


def _full_name(family_title: str, name: str) -> str:
    """Prefix the family title unless the variant name already names the product (as the page parser does)."""
    name = " ".join((name or "").split())
    title = " ".join((family_title or "").split()).strip("«»")
    tw = _words(title)
    if not tw or title.lower() in name.lower() or len(tw & _words(name)) / len(tw) >= 0.6:
        return name
    return f"{title}: {name}" if name else title


def _base(fam: ConfiguratorFamily) -> dict:
    r = fam.row
    return dict(vendor=r.get("vendor"), vendor_slug=r.get("vendor_slug"), family_slug=r.get("family_slug"),
                family_title=r.get("family_title"), source_file=r.get("source_file"))


def rows_from_collection(fam: ConfiguratorFamily, payload: dict) -> list[dict]:
    rows = []
    vendor_slug = fam.row.get("vendor_slug")
    for p in (payload.get("result") or {}).get("products") or []:
        price, list_price = _dec(p.get("priceWithDiscount")), _dec(p.get("priceWithoutDiscount"))
        price = price or None
        list_price = list_price or price
        lid = p.get("id")
        real_sku = (p.get("sku") or "").strip()
        sku = real_sku or f"STORE-ID-{lid}"
        vat = _vat_fraction(p.get("vat"))
        name = (p.get("name") or "").strip()
        base = _base(fam)
        base["vendor"] = base["vendor"] or p.get("vendorName")
        if p.get("link"):
            url = BASE + p["link"]
        else:  # SKU pages live at /<vendor>/<sku lower>-<licence id>/ (works for Dr.Web, not always for PRO32)
            url = f"{BASE}/{vendor_slug}/{real_sku.lower()}-{lid}/" if lid and real_sku else None
        rows.append(dict(
            sku=sku, **base, series=p.get("shortConfiguration"), name=name,
            full_name=_full_name(fam.row.get("family_title") or "", name), price=price, list_price=list_price,
            currency="RUB", vat=vat,
            min_qty=_num(p.get("minQuantity")), max_qty=_num(p.get("maxQuantity")),
            delivery_days=_num(p.get("deliveryDays")), delivery_text=p.get("deliveryText"),
            url=url, licence_id=lid, url_guessed=not p.get("link"), on_request=price is None,
            shape="configurator", source="configurator", sku_synthetic=not real_sku,
            vat_inferred=False, delivery_inferred=False, also_in=[], sku_offers=1))
    return rows


def rows_from_result(fam: ConfiguratorFamily, payload: dict) -> list[dict]:
    rows = []
    for model in payload.get("models") or []:
        for lic in (model.get("licenses") or {}).values():
            price_obj = lic.get("price") or {}
            price = _dec(price_obj.get("with_discount")) or None
            list_price = _dec(price_obj.get("without_discount")) or price
            lid = lic.get("id")
            real_sku = (lic.get("sku") or "").strip()
            vat = None
            for label in lic.get("labels") or []:
                m = _VAT_LABEL.search(htmlmod.unescape(label.get("name") or ""))
                if m:
                    vat = Decimal(m.group(1)) / 100
            name = (lic.get("name") or model.get("name") or "").strip()
            series = (model.get("name") or "").strip()
            rows.append(dict(
                sku=real_sku or f"STORE-ID-{lid}", **_base(fam), series=series if series != name else None,
                name=name, full_name=_full_name(fam.row.get("family_title") or "", name), price=price,
                list_price=list_price, currency="RUB", vat=vat,
                min_qty=_num(lic.get("min_quantity")), max_qty=_num(lic.get("max_quantity")),
                delivery_days=None, delivery_text=None,
                url=BASE + lic["link"] if lic.get("link") else None, licence_id=lid, url_guessed=False,
                on_request=price is None, shape="configurator_only", source="configurator",
                sku_synthetic=not real_sku, vat_inferred=False, delivery_inferred=False, also_in=[], sku_offers=1))
    return rows


# --- fetching -----------------------------------------------------------------------------------------

class _Stop(Exception):
    """This family cannot go on (transport error, unexpected status). The rows fetched so far and the
    requests used ride on the exception (`rows`, `used`)."""

    rows: list[dict]
    used: int


class ConfiguratorBlocked(_Stop):
    """The store refused a plain public request (401/403/429 or a non-JSON block/captcha page).
    We never work around that: the whole run stops."""


async def _json(client: httpx.AsyncClient, limiter: RateLimiter, method: str, url: str, **kw) -> dict:
    await limiter.acquire()
    try:
        resp = await client.request(method, url, headers=_HEADERS, **kw)
    except httpx.HTTPError as exc:
        raise _Stop(f"{method} {url}: {exc}") from exc
    if resp.status_code in (401, 403, 429):
        raise ConfiguratorBlocked(f"{method} {url} -> {resp.status_code}")
    if resp.status_code != 200:
        raise _Stop(f"{method} {url} -> {resp.status_code}")
    try:
        return json.loads(resp.text, parse_float=Decimal)
    except ValueError as exc:  # block page / captcha: not a plain public answer
        raise ConfiguratorBlocked(f"{method} {url}: non-JSON answer ({resp.headers.get('content-type')})") from exc


def _wizard_form(fam: ConfiguratorFamily, values: tuple[tuple[str, str], ...]) -> dict:
    form: dict[str, str] = {"family_id": str(fam.family_id)}
    if values:
        form["filter_id"] = values[-1][0]
        for _group, value in values:
            form[f"filter[{value}]"] = "on"
    return form


async def fetch_family(client: httpx.AsyncClient, fam: ConfiguratorFamily, *, budget: int,
                       rate: float = 1.0, limiter: RateLimiter | None = None) -> tuple[list[dict], int]:
    """All offers reachable within `budget` requests (0 = none at all). Returns (rows deduplicated by licence
    id, requests used). Raises ConfiguratorBlocked when the store refuses and _Stop on a transport error or an
    unexpected status (the rows fetched so far ride on the exception). Pass the run's shared `limiter`."""
    limiter = limiter or RateLimiter(rate)
    by_id: dict = {}
    used = 0
    target = fam.offer_count
    if budget <= 0:
        return [], 0
    try:
        if fam.kind == "simple":
            for filt in simple_filter_sets(fam):
                if used >= budget or (target and len(by_id) >= target):
                    break
                params = [(f"filter[{g}][]", v) for g, v in filt.items()] + [("family_id", str(fam.family_id))]
                used += 1
                payload = await _json(client, limiter, "GET", COLLECTION_URL, params=params)
                for r in rows_from_collection(fam, payload):
                    by_id[r["licence_id"] or r["url"]] = r
        else:
            used += 1
            payload = await _json(client, limiter, "POST", RESULT_URL, data=_wizard_form(fam, ()))
            for r in rows_from_result(fam, payload):
                by_id[r["licence_id"] or r["url"]] = r
            groups = {g: list(vals) for g, vals in (payload.get("filters") or {}).items()}
            singles = [((g, v),) for g, vals in groups.items() for v in vals]
            pairs = [(a, b) for (a,), (b,) in itertools.combinations(singles, 2) if a[0] != b[0]]
            for values in singles + pairs:
                if used >= budget or (target and len(by_id) >= target):
                    break
                used += 1
                payload = await _json(client, limiter, "POST", RESULT_URL, data=_wizard_form(fam, values))
                for r in rows_from_result(fam, payload):
                    by_id[r["licence_id"] or r["url"]] = r
    except _Stop as exc:
        exc.rows, exc.used = list(by_id.values()), used
        raise
    return list(by_id.values()), used


async def fetch_all(families: list[ConfiguratorFamily], *, max_requests: int = MAX_REQUESTS,
                    client: httpx.AsyncClient | None = None,
                    rate: float = 1.0) -> tuple[list[dict], dict[str, tuple[int, int]]]:
    """Fetch every family within `max_requests` in total, through ONE rate limiter.

    Stats per family slug: (offers, requests). Markers: '_blocked' (the store refused; run stopped),
    '_incomplete' (a refusal, a transport error, families skipped for lack of budget, or a family that spent
    its share below its known offer count). Each marker maps
    to (count, 0).
    """
    own = client is None
    client = client or make_direct_client(frozenset({"store.softline.ru"}))
    limiter = RateLimiter(rate)
    rows: list[dict] = []
    stats: dict[str, tuple[int, int]] = {}
    left = max(0, max_requests)
    problems = 0
    try:
        for i, fam in enumerate(families):
            if left <= 0:
                problems += len(families) - i
                log.warning("request cap reached: %d families not fetched", len(families) - i)
                break
            share = math.ceil(left / (len(families) - i))  # spread what is left; never more than `left`
            slug = fam.row["family_slug"]
            try:
                got, used = await fetch_family(client, fam, budget=share, limiter=limiter)
            except ConfiguratorBlocked as exc:
                log.warning("store refused a plain request, stopping the run: %s", exc)
                rows.extend(exc.rows)
                stats[slug] = (len(exc.rows), exc.used)
                stats["_blocked"] = (1, 0)
                problems += len(families) - i
                break
            except _Stop as exc:
                log.warning("configurator %s stopped: %s", slug, exc)
                got, used = exc.rows, exc.used
                problems += 1
            else:
                if fam.offer_count and len(got) < fam.offer_count and used >= share:
                    log.warning("configurator %s: budget of %d requests spent at %d of %d offers",
                                slug, share, len(got), fam.offer_count)
                    problems += 1
            left -= used
            rows.extend(got)
            stats[slug] = (len(got), used)
    finally:
        if own:
            await client.aclose()
    if problems:
        stats["_incomplete"] = (problems, 0)
    return rows, stats


def _json_default(value):
    if isinstance(value, Decimal):
        return format(value, "f")  # decimal string, exact
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def write_output(rows: list[dict], out: Path, *, complete: bool) -> Path:
    """Write rows to a temp file; rename it over `out` only when `complete`, else keep it as `<out>.partial`
    and leave the last complete output untouched. Returns the path written."""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False, default=_json_default) + "\n")
    target = out if complete else out.with_name(out.name + ".partial")
    os.replace(tmp, target)
    return target


def configurator_families(families_path: Path, raw_dir: Path) -> list[ConfiguratorFamily]:
    out = []
    for fam in read_jsonl(families_path):
        if fam.get("shape") in ("configurator", "configurator_only"):
            out.append(discover_family(fam, raw_dir))
    out.sort(key=lambda f: (f.kind != "simple", f.row["family_slug"]))  # cheap, complete ones first
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mprobot.catalog.configurator", description=__doc__.split("\n\n")[0])
    ap.add_argument("--families", type=Path, default=ROOT / "crawl" / "families.jsonl")
    ap.add_argument("--raw", type=Path, default=ROOT / "crawl" / "raw" / "families")
    ap.add_argument("--out", type=Path, default=ROOT / "crawl" / "catalog_configurator.jsonl")
    ap.add_argument("--max-requests", type=int, default=MAX_REQUESTS)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not args.families.exists():
        print(f"families file not found: {args.families}", file=sys.stderr)
        return 2
    fams = configurator_families(args.families, args.raw)
    rows, stats = asyncio.run(fetch_all(fams, max_requests=min(args.max_requests, MAX_REQUESTS)))
    blocked = stats.pop("_blocked", None) is not None
    incomplete = stats.pop("_incomplete", None) is not None
    if not rows:
        print("no configurator offers fetched; output not written", file=sys.stderr)
        return 3 if blocked else 1
    written = write_output(rows, args.out, complete=not incomplete)
    for slug, (n, used) in stats.items():
        print(f"{slug}: offers={n} requests={used}")
    print(f"total offers={len(rows)} requests={sum(u for _, u in stats.values())} -> {written}")
    if incomplete:
        print(f"run incomplete: {args.out} keeps the last complete output; partial result in {written}",
              file=sys.stderr)
    if blocked:
        print("stopped: the store refused a plain public request (see log); nothing was worked around",
              file=sys.stderr)
        return 3
    return 4 if incomplete else 0


if __name__ == "__main__":
    raise SystemExit(main())
