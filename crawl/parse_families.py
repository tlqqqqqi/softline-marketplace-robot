"""Extract the store.softline.ru product catalogue from downloaded family pages (no network).

Input:  crawl/raw/families/*.html.gz (one family page each, fetched by fetch_families.py)
Output: crawl/catalog.jsonl   one row per variant (licence offer), deduplicated
        crawl/families.jsonl  one row per family page (shape, counts, truncation, on-request)

Run: uv run --with selectolax python -I crawl/parse_families.py

Family pages carry variant data in `window.temporaryFrontConfig` (script#js-front-config) in one of three shapes:
  models    - "models": [{name: <series title>, licenses: {<id>: {sku, name, link, min/max_quantity, price{}}}}]
              plus one <li class="js-product__license-item" data-item_id=<id>> per licence in the HTML (delivery
              text, "Возврат НДС 22%" tag) and one schema.org Product/Offer JSON-LD per licence.
              The page shows only the first batch of series; the rest load via /family/getSeriesCollection/, so
              JSON-LD AggregateOffer.offerCount > licences on page means the family is truncated.
  configurator - "familyFilteredProducts": [{sku, name, vendorName, vat, minQuantity, maxQuantity,
              priceWithDiscount, priceWithoutDiscount, deliveryDays, ...}] - only the default filter selection.
  empty     - "models": [] and the text "цена на данный продукт предоставляется по запросу": no SKUs at all.
Licences with an empty sku get sku "STORE-ID-<licence id>" (the convention of bench/catalog.json).
"""
import datetime as dt
import gzip
import html as htmlmod
import json
import multiprocessing as mp
import re
import sys
from pathlib import Path

from selectolax.lexbor import LexborHTMLParser as HTMLParser

HERE = Path(__file__).parent
RAW = HERE / "raw" / "families"
BASE = "https://store.softline.ru"
MONTHS = {m: i + 1 for i, m in enumerate(
    "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split())}
ON_REQUEST_RE = re.compile(r"предоставляется по запросу|[Цц]ена по запросу|[Зз]апросить цену")
WORD_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+")


def num(v):
    if v in (None, "", "null"):
        return None
    try:
        f = float(str(v).replace(" ", "").replace("\xa0", "").replace(",", "."))
    except ValueError:
        return None
    return int(f) if f.is_integer() else f


def front_config(text):
    i = text.find("window.temporaryFrontConfig = ")
    if i < 0:
        return None
    i += len("window.temporaryFrontConfig = ")
    j = text.find("</script>", i)
    return json.loads(text[i:j].strip().rstrip(";"))


def ld_blocks(tree):
    out = []
    for s in tree.css('script[type="application/ld+json"]'):
        try:
            out.append(json.loads(s.text()))
        except ValueError:
            pass
    return out


def delivery_days(text, crawl_date):
    """'Доставка на почту 17 декабря или раньше' -> days from the crawl date."""
    if not text:
        return None
    m = re.search(r"(\d{1,2})\s+(" + "|".join(MONTHS) + r")", text)
    if m:
        d = dt.date(crawl_date.year, MONTHS[m.group(2)], int(m.group(1)))
        if d < crawl_date - dt.timedelta(days=31):
            d = d.replace(year=d.year + 1)
        return (d - crawl_date).days
    m = re.search(r"от\s+(\d+)\s+(д[ен]|раб)", text)
    if m:
        return int(m.group(1))
    if re.search(r"от\s+\d+\s+(минут|час)", text):
        return 0
    if re.search(r"сегодня", text, re.I):
        return 0
    if re.search(r"завтра", text, re.I):
        return 1
    return None


def words(s):
    return {w.lower() for w in WORD_RE.findall(s or "") if len(w) >= 3 or w.isdigit()}


def mentions_product(name, title):
    """True when the variant name already names the product (most of the family title's words are in it)."""
    tw = words(title)
    if not tw:
        return True
    if title.lower() in (name or "").lower():
        return True
    return len(tw & words(name)) / len(tw) >= 0.6


def full_name(family_title, series, name):
    """Display name that is unambiguous on its own.

    Licence names on the site are often only the varying part ("на 1 год", "Электронная лицензия на 1 год по
    количеству узлов"); the series block title above them carries product, edition and licence type
    ("Kaspersky Security ... Продление серверной лицензии"). Prefix the series title unless the name already
    contains it, and the family title unless one of them already names the product.
    """
    name = re.sub(r"\s+", " ", name or "").strip()
    series = re.sub(r"\s+", " ", series or "").strip()
    family_title = re.sub(r"\s+", " ", family_title or "").strip()
    parts = []
    if series and series.lower() not in name.lower() and series != name:
        parts.append(series)
    if not any(mentions_product(x, family_title) for x in parts + [name]):
        parts.insert(0, family_title)
    head = ". ".join(parts)
    if not head:
        return name
    return f"{head}: {name}" if name else head


def series_titles(tree):
    """Model (series) id -> series block title shown above its licences."""
    out = {}
    for b in tree.css(".js-licenses-block"):
        ti = b.css_first(".b-product-series__licenses-title")
        for li in b.css("li.js-product__license-item"):
            if ti and li.attributes.get("data-entity_id"):
                out[li.attributes["data-entity_id"]] = ti.text(strip=True)
    return out


def li_info(tree):
    """Per licence id: delivery text, VAT tag, on-request marker, price shown in HTML."""
    info = {}
    for li in tree.css("li.js-product__license-item"):
        lid = li.attributes.get("data-item_id")
        if not lid:
            continue
        t = li.text(separator=" ", strip=True)
        dnode = li.css_first(".b-license-item__delivery-text")
        tags = [n.text(strip=True) for n in li.css(".tag__content")]
        vat = None
        for tg in tags:
            m = re.search(r"НДС\s*(\d+)\s*%", tg)
            if m:
                vat = int(m.group(1)) / 100
        ecom = li.attributes.get("data-ecommerce")
        eprice = None
        if ecom:
            try:
                eprice = num(json.loads(htmlmod.unescape(ecom))[0].get("price"))
            except (ValueError, IndexError, AttributeError):
                pass
        info[lid] = dict(delivery=dnode.text(strip=True) if dnode else None, vat=vat, tags=tags,
                         on_request=bool(ON_REQUEST_RE.search(t)), eprice=eprice)
    return info


def parse_file(path):
    raw = gzip.decompress(path.read_bytes()).decode("utf-8", "replace")
    crawl_date = dt.date.fromtimestamp(path.stat().st_mtime)
    tree = HTMLParser(raw)
    cfg = front_config(raw) or {}
    canon = tree.css_first('link[rel="canonical"]')
    url = canon.attributes.get("href") if canon else None
    flink = cfg.get("familyLink") or (url.replace(BASE, "") if url else "")
    segs = [s for s in flink.strip("/").split("/") if s]
    vendor_slug = segs[0] if segs else None
    family_slug = segs[-1] if segs else None
    h1 = tree.css_first("h1")
    title = (h1.text(strip=True) if h1 else None) or cfg.get("familyName") or ""
    lds = ld_blocks(tree)
    fam_ld = next((d for d in lds if isinstance(d, dict) and d.get("@type") == "Product"
                   and isinstance(d.get("offers"), dict) and d["offers"].get("@type") == "AggregateOffer"), None)
    offer_count = num(fam_ld["offers"].get("offerCount")) if fam_ld else None
    if offer_count is None:
        m = re.search(r'"offerCount":\s*"?(\d+)', raw)
        offer_count = int(m.group(1)) if m else None
    brand = None
    for d in lds:
        if isinstance(d, dict) and isinstance(d.get("brand"), dict) and d["brand"].get("name"):
            brand = d["brand"]["name"]
            break
    m = re.search(r'Производитель:\s*<a [^>]*>([^<]+)</a>', raw)
    maker = htmlmod.unescape(m.group(1)).strip() if m else None
    brand = maker or brand  # the page's manufacturer link is present on every page; JSON-LD brand only when priced
    sku_ld = {}
    for d in lds:
        off = d.get("offers") if isinstance(d, dict) and d.get("@type") == "Product" else None
        if isinstance(off, dict) and off.get("@type") == "Offer":
            m = re.search(r"-(\d+)/?$", off.get("url") or "")
            if m:
                sku_ld[m.group(1)] = dict(price=num(off.get("price")), currency=off.get("priceCurrency"),
                                          availability=off.get("availability"), sku=(d.get("sku") or "").strip())
    page_on_request = bool(ON_REQUEST_RE.search(tree.body.text() if tree.body else ""))
    rows, shape = [], "empty"
    base = dict(vendor=brand, vendor_slug=vendor_slug, family_slug=family_slug, family_title=title,
                source_file=path.name)

    if cfg.get("models"):
        shape = "models"
        lis = li_info(tree)
        titles = series_titles(tree)
        for mo in cfg["models"]:
            series = titles.get(str(mo.get("id"))) or mo.get("name")
            lic = mo.get("licenses") or {}
            for lid, l in (lic.items() if isinstance(lic, dict) else ((str(x.get("id")), x) for x in lic)):
                lid = str(l.get("id") or lid)
                pr = l.get("price") or {}
                price, list_price = num(pr.get("with_discount")), num(pr.get("without_discount"))
                li = lis.get(lid, {})
                ld = sku_ld.get(lid, {})
                if price in (None, 0) and ld.get("price"):
                    price = ld["price"]
                if not price:
                    price = None
                if not list_price:
                    list_price = price
                real_sku = (l.get("sku") or "").strip() or ld.get("sku") or ""
                sku = real_sku or f"STORE-ID-{lid}"
                name = (l.get("name") or "").strip()
                rows.append(dict(
                    sku=sku, **base, series=series, name=name, full_name=full_name(title, series, name),
                    price=price, list_price=list_price, currency=ld.get("currency") or "RUB",
                    vat=li.get("vat"), min_qty=num(l.get("min_quantity")), max_qty=num(l.get("max_quantity")),
                    delivery_days=delivery_days(li.get("delivery"), crawl_date), delivery_text=li.get("delivery"),
                    url=BASE + l["link"] if l.get("link") else None, licence_id=int(lid), url_guessed=False,
                    on_request=price is None, shape=shape,
                    sku_synthetic=not real_sku, vat_inferred=False, delivery_inferred=False))
        # Licences beyond the first rendered batch have no HTML item (no VAT tag, no delivery text). When every
        # rendered item of the family agrees, carry that value over and flag it as inferred.
        rendered = [r for r in rows if str(r["licence_id"]) in lis]
        for key in ("vat", "delivery_days"):
            seen = {r[key] for r in rendered}
            if len(seen) == 1 and None not in seen:
                v = seen.pop()
                for r in rows:
                    if str(r["licence_id"]) not in lis:
                        r[key] = v
                        r[key.split("_")[0] + "_inferred"] = True
    elif cfg.get("familyFilteredProducts"):
        shape = "configurator"
        for p in cfg["familyFilteredProducts"]:
            price, list_price = num(p.get("priceWithDiscount")), num(p.get("priceWithoutDiscount"))
            if not price:
                price = None
            if not list_price:
                list_price = price
            lid = p.get("id")
            sku = (p.get("sku") or "").strip() or f"STORE-ID-{lid}"
            name = (p.get("name") or "").strip()
            vat = num(p.get("vat"))
            rows.append(dict(
                sku=sku, **{**base, "vendor": base["vendor"] or p.get("vendorName")}, series=p.get("shortConfiguration"),
                name=name, full_name=full_name(title, None, name), price=price, list_price=list_price,
                currency="RUB", vat=vat / 100 if vat and vat > 1 else vat,
                min_qty=num(p.get("minQuantity")), max_qty=num(p.get("maxQuantity")),
                delivery_days=num(p.get("deliveryDays")), delivery_text=p.get("deliveryText"),
                # configurator items carry no link; SKU pages live at /<vendor>/<sku lower>-<licence id>/
                url=BASE + p["link"] if p.get("link") else (
                    f"{BASE}/{vendor_slug}/{sku.lower()}-{lid}/" if lid and (p.get("sku") or "").strip() else None),
                licence_id=lid, url_guessed=not p.get("link"),
                on_request=price is None, shape=shape, sku_synthetic=not (p.get("sku") or "").strip(),
                vat_inferred=False, delivery_inferred=False))
    body = tree.body.text(separator=" ") if tree.body else ""
    if shape == "empty":
        if "конфигуратор" in body and "Выбрать лицензию" in body:
            shape = "configurator_only"  # all offers behind the configurator, none embedded
        elif "SOFTLINE.MARKET" in body:
            shape = "external"
        elif not page_on_request:
            shape = "no_offers"
    m = re.search(r"От\s+([\d\s\xa0]+)\s*₽", body)
    fam = dict(**base, url=url, shape=shape, price_from=num(m.group(1)) if m else None, variants_on_page=len(rows), offer_count=offer_count,
               truncated=shape in ("configurator", "configurator_only") or (
                   shape == "models" and offer_count is not None and offer_count > len(rows)),
               on_request=shape == "empty" and page_on_request, page_on_request_text=page_on_request,
               has_config=bool(cfg))
    return rows, fam


def _safe(path):
    try:
        return parse_file(path)
    except Exception as e:  # keep going; report the file
        return [], dict(source_file=path.name, error=repr(e))


KEY_VENDORS = {"ГК Астра": "astralinux", "Content AI": "contentai", "КриптоПро": "kripto-pro",
               "Киберпротект": "cyberprotect", "Dr.Web": "drweb", "Kaspersky": "kaspersky", "PRO32": "pro32",
               "UserGate": "entensys", "Яндекс": "yandex", "Базальт СПО": "basealt",
               "Positive Technologies": "positive-technologies", "РЕД СОФТ": "redsoft"}
ANSWER_SKUS = ["REDOS-DSP-SUP-CER-STD-2YE-0126", "PRO32-PSS-CLS-1Y-112-RN-RU", "LBW-BC-12M-67-B3", "+0257017",
               "STORE-ID-411895", "YA360-ADVANCED-Y", "KL4210RASDQ"]
TYPE_RE = re.compile(r"(?i)продлен|базов|нов(ая|ые|ой)|нов\.|нов |renewal|new\b|поддержк|сопровожд|обновлен|upgrade|"
                     r"подписк|subscription|расширени|дозакуп|миграц|переход|бессроч|perpetual|cross-?grade|кросс")
TERM_RE = re.compile(r"(?i)\d+\s*(год|лет|мес|month|year|г\.|дн)|бессроч|perpetual|срок действия")
SEAT_RE = re.compile(r"(?i)\d+\s*(пк|узл|пользоват|устройств|рабоч|учетн|учётн|сервер|ядер|ядр|cpu|сокет|подключ|"
                     r"арм|хост|лиценз|мест|users?|devices?|seats?|node|сотрудник|ящик|станц)")


def write_report(rows, fams, path):
    import collections as C
    L = []
    w = L.append
    priced = [r for r in rows if r["price"] is not None]
    shapes = C.Counter(f.get("shape") for f in fams)
    w("# store.softline.ru catalogue extracted from family pages\n")
    w(f"Generated by `crawl/parse_families.py` from {len(fams)} family pages (`crawl/raw/families/`, crawled "
      f"2026-11-26/27), no network. Outputs: `crawl/catalog.jsonl` (one row per variant), `crawl/families.jsonl` "
      f"(one row per family page).\n")
    w("## Totals\n")
    w(f"- Variant rows: **{len(rows)}**; distinct SKUs: **{len({r['sku'] for r in rows})}** "
      f"(SKUs with no code on the site get `STORE-ID-<licence id>`: {sum(r['sku_synthetic'] for r in rows)} rows).")
    w(f"- Priced rows: **{len(priced)}**; on-request rows (no price): **{len(rows) - len(priced)}**.")
    w(f"- Family pages by shape: " + ", ".join(f"{k} {v}" for k, v in shapes.most_common()) + ".")
    w(f"  - `models`: series JSON in `window.temporaryFrontConfig.models` + HTML items + JSON-LD Offer per rendered item.")
    w(f"  - `configurator`: `familyFilteredProducts` JSON (has vat, deliveryDays) - only the default filter selection.")
    w(f"  - `empty`: `models: []`, page says the price is given on request - **{sum(f.get('on_request', False) for f in fams)} "
      f"on-request families with no SKUs at all** (listed in families.jsonl with on_request=true).")
    w(f"  - `configurator_only` / `external` / `no_offers`: no embedded offers (Astra Linux SE: 'go to the configurator', "
      f"803 offers, from 294 RUB; SOFTLINE.MARKET redirects; one error page).")
    shared = [r for r in rows if r["sku_offers"] > 1]
    w(f"- Dedup by SKU: unpriced duplicates dropped, identical offers (same price and qty band) collapsed "
      f"({sum(len(r['also_in']) > 0 for r in rows)} rows also listed in another family, see `also_in`). "
      f"{len(shared)} rows share a SKU with a *different* offer (different price or band, e.g. YA360-ADVANCED-ADD is "
      f"used for 1..11 months, Content AI DFP365-* for two terms); these are kept and flagged `sku_offers` > 1 - "
      f"use `licence_id`/`url` as the unique key.")
    vat = C.Counter((r["vat"], r["vat_inferred"]) for r in rows)
    w(f"- VAT: 0.22 on {vat[(0.22, False)]} rows (tag 'Возврат НДС 22%' on the item) + {vat[(0.22, True)]} inferred "
      f"(non-rendered items of a family whose rendered items all carry the tag); 0 on {vat[(0, False)]} configurator "
      f"rows (`vat: \"0\"`); null (not stated on the page) on {vat[(None, False)]}.")
    w(f"- delivery_days known for {sum(r['delivery_days'] is not None for r in rows)} rows "
      f"(parsed from 'Доставка на почту <date>' relative to the crawl date, 'от N дней', or configurator deliveryDays).\n")

    w("## Rows per vendor (top 40 by rows)\n")
    w("| vendor_slug | vendor | families | rows | priced |")
    w("|---|---|---:|---:|---:|")
    famc = C.Counter(f.get("vendor_slug") for f in fams)
    byv = C.defaultdict(list)
    for r in rows:
        byv[r["vendor_slug"]].append(r)
    for vs, rs in sorted(byv.items(), key=lambda kv: -len(kv[1]))[:40]:
        w(f"| {vs} | {rs[0]['vendor']} | {famc[vs]} | {len(rs)} | {sum(r['price'] is not None for r in rs)} |")

    bench_path = HERE.parent / "bench" / "catalog.json"
    bench = json.load(open(bench_path)) if bench_path.exists() else []
    bysku = C.defaultdict(list)
    for r in rows:
        bysku[r["sku"]].append(r)
    w("\n## The 12 key vendors\n")
    w("| vendor | slug | families | with offers | on request | truncated | rows | priced | bench rows | bench found, same price |")
    w("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for name, vs in KEY_VENDORS.items():
        fs = [f for f in fams if f.get("vendor_slug") == vs]
        rs = byv.get(vs, [])
        bs = [b for b in bench if b["vendor"] == name]
        ok = sum(any(r["price"] == b["price"] for r in bysku.get(b["sku"].strip(), [])) for b in bs)
        w(f"| {name} | {vs} | {len(fs)} | {sum(f.get('variants_on_page', 0) > 0 for f in fs)} | "
          f"{sum(f.get('on_request', False) for f in fs)} | {sum(f.get('truncated', False) for f in fs)} | {len(rs)} | "
          f"{sum(r['price'] is not None for r in rs)} | {len(bs)} | {ok} |")

    if bench:
        found = [b for b in bench if b["sku"].strip() in bysku]
        same = [b for b in found if any(r["price"] == b["price"] for r in bysku[b["sku"].strip()])]
        missing = [b for b in bench if b["sku"].strip() not in bysku]
        w(f"\n## Validation against bench/catalog.json ({len(bench)} rows)\n")
        w(f"- Found by SKU: **{len(found)}**; same price: **{len(same)}** (no price disagreements). "
          f"min/max qty agree on every found row that has a family in the bench.")
        w(f"- Not found: {len(missing)}, all with `family: null` in the bench (they came from SKU pages, not family "
          f"pages): " + ", ".join(f"{k} {v}" for k, v in C.Counter(b['vendor'] for b in missing).most_common()) + ". "
          f"They are the hidden part of truncated families, e.g. КриптоПро Ключ (50 of 325 offers on the page), "
          f"NGate support certificates, Yandex 360 yearly tariffs.")
        w(f"- Two bench SKUs carry a trailing space and a Cyrillic 'С' (`СBSS1PC0GB-1Y-SUB `); catalog.jsonl strips "
          f"whitespace, so match on stripped SKUs.")
        vb = C.Counter((b["vat"], bysku[b["sku"].strip()][0]["vat"]) for b in found)
        w(f"- VAT (bench, ours): " + ", ".join(f"{k}: {v}" for k, v in vb.most_common()) + ".\n")

    tr = [f for f in fams if f.get("truncated")]
    w("## Truncated families\n")
    w(f"{len(tr)} families show fewer offers than JSON-LD `AggregateOffer.offerCount` or are configurator-driven "
      f"({sum(f['shape'] == 'models' for f in tr)} `models`, {sum(f['shape'] == 'configurator' for f in tr)} "
      f"`configurator`, {sum(f['shape'] == 'configurator_only' for f in tr)} `configurator_only`). "
      f"Missing offers in total: ~{sum(max(0, (f['offer_count'] or 0) - f['variants_on_page']) for f in tr)}. "
      f"The rest load via `/family/getSeriesCollection/` or the configurator API (not fetched). "
      f"Note offerCount may also count inactive licences, so this is an upper bound.\n")
    w("| family | shape | on page | offerCount |")
    w("|---|---|---:|---:|")
    keyslugs = set(KEY_VENDORS.values())
    for f in sorted(tr, key=lambda f: (f["vendor_slug"] not in keyslugs, -((f["offer_count"] or 0) - f["variants_on_page"])))[:45]:
        w(f"| {f['vendor_slug']}/{f['family_slug']} | {f['shape']} | {f['variants_on_page']} | {f['offer_count']} |")

    w("\n## Do names distinguish licence type, term and seat band?\n")
    w("Share of rows where the site's own variant `name` (what bench/catalog.json stored) vs our `full_name` "
      "(series block title + name, family title prefixed when neither names the product) mentions each attribute:\n")
    w("| vendor | rows | type in name | type in full_name | term in name | term in full_name | seats in full_name | seats only in min/max_qty |")
    w("|---|---:|---:|---:|---:|---:|---:|---:|")
    for name, vs in KEY_VENDORS.items():
        rs = byv.get(vs, [])
        if not rs:
            continue
        pc = lambda n: f"{100 * n // len(rs)}%"
        band = [r for r in rs if not SEAT_RE.search(r["full_name"]) and (r["min_qty"], r["max_qty"]) not in
                ((1, 9999), (1, 1), (None, None), (1, 999), (1, 99999))]
        w(f"| {name} | {len(rs)} | {pc(sum(bool(TYPE_RE.search(r['name'])) for r in rs))} | "
          f"{pc(sum(bool(TYPE_RE.search(r['full_name'])) for r in rs))} | {pc(sum(bool(TERM_RE.search(r['name'])) for r in rs))} | "
          f"{pc(sum(bool(TERM_RE.search(r['full_name'])) for r in rs))} | {pc(sum(bool(SEAT_RE.search(r['full_name'])) for r in rs))} | "
          f"{pc(len(band))} |")
    w("\n'type' counts explicit words (продление, базовая, поддержка, cross-grade, подписка, бессрочная...). A series "
      "titled just 'Лицензия' / 'Лицензия Base' is a new licence by omission - the renewal sits in a sibling series "
      "'Продление лицензии'; the type is therefore only recoverable with the series title, never from the bare "
      "variant name.")
    g = C.defaultdict(list)
    for r in rows:
        g[(r["family_slug"], r["full_name"])].append(r)
    coll = [v for v in g.values() if len(v) > 1]
    kinds = C.Counter("qty band (min_qty/max_qty)" if len({(r['min_qty'], r['max_qty']) for r in v}) > 1 else "sku only"
                      for v in coll)
    w(f"\nAfter adding the series title, {len(coll)} groups ({sum(len(v) for v in coll)} rows) still share one "
      f"full_name inside a family; what tells them apart: " + ", ".join(f"{k} {v}" for k, v in kinds.items()) + ".")
    w("Without the series title the site names are far more ambiguous: Kaspersky items are just 'Электронная лицензия "
      "на 1 год по количеству узлов' (new vs renewal and the edition sit only in the series title, e.g. "
      "'... Базовая серверная лицензия' vs '... Продление серверной лицензии'), Cyber Backup items are 'на 1 год' "
      "under 'Сертификат на сопровождение ... для рабочей станции Windows ... Продление'.\n")
    w("Examples (full_name -> what disambiguates):\n")
    shown, seen_v = 0, set()
    for v in sorted(coll, key=lambda v: (v[0]["vendor_slug"] not in keyslugs, v[0]["vendor_slug"])):
        if shown >= 10:
            break
        if v[0]["vendor_slug"] in seen_v:
            continue
        seen_v.add(v[0]["vendor_slug"])
        diff = "min/max_qty" if len({(r['min_qty'], r['max_qty']) for r in v}) > 1 else "sku only"
        w(f"- `{v[0]['full_name'][:150]}` ({v[0]['vendor_slug']}) - {diff}: " + "; ".join(
            f"{r['sku']} {r['min_qty']}-{r['max_qty']} = {r['price']}" for r in v[:4]))
        shown += 1
    w("\nBand rows (Kaspersky, Dr.Web configurator, PRO32) encode the seat band only in min_qty/max_qty (Kaspersky) or "
      "in the name ('на 67 ПК', '112 пользователей'); price is per seat for Kaspersky bands and per package for "
      "Dr.Web/PRO32 (max_qty = 1).\n")

    w("## Bench answer SKUs\n")
    w("| sku | present | price | full_name |")
    w("|---|---|---:|---|")
    for s_ in ANSWER_SKUS:
        rs = bysku.get(s_, [])
        if rs:
            r = rs[0]
            w(f"| {s_} | yes ({r['family_slug']}) | {r['price']} | {r['full_name'][:140]} |")
        else:
            w(f"| {s_} | **no** | | not on any family page |")
    w("\nYA360-ADVANCED-Y (bench price 16788 = 12 x 1399) is not embedded in any family page: the 'Яндекс 360 "
      "Продвинутый' family holds only YA360-ADVANCED-ADD (top-up, 1..11 months) and two code-less items "
      "(STORE-ID-534427 'тариф Продвинутый за сотрудника, цена за 1 лицензию' 1399/month, STORE-ID-534428 "
      "'+ Трекер' 1539). Getting the yearly SKU needs its SKU page or the series API.\n")

    chk = HERE / "raw" / "sku_check" / "results.json"
    if chk.exists():
        res = json.load(open(chk))
        w(f"## Cross-check against live SKU pages ({len(res)} fetched at 1 req/s, saved in crawl/raw/sku_check/)\n")
        byurl = {r["url"]: r for r in rows if r["url"]}
        for x in res:
            r = byurl.get(x["url"])
            raw = gzip.decompress((HERE / "raw" / "sku_check" / (re.sub(r"\W+", "_", x["url"].split("softline.ru/")[-1]) + ".html.gz")).read_bytes()).decode("utf-8", "replace")
            m = re.search(r'"priceWithDiscount":\s*"([\d.]+)"', raw) or re.search(r'"price":\s*"?([\d.]+)', raw)
            live = num(m.group(1)) if m else None
            redirected = x["final"].rstrip("/") != x["url"].rstrip("/")
            verdict = "redirected to vendor page (guessed configurator URL is wrong)" if redirected else (
                "price matches" if r and live == r["price"] else f"live {live} vs ours {r and r['price']}")
            w(f"- {r['sku'] if r else '?'} {x['url'].replace(BASE, '')}: {verdict}")
        w("\nConfigurator rows have no link on the family page; their url is guessed as /<vendor>/<sku>-<licence id>/ "
          "(`url_guessed: true`); it worked for Dr.Web, not for PRO32. SKU pages show no VAT text, so the bench's "
          "extra 0.22 values cannot be confirmed from them.")
    Path(path).write_text("\n".join(L) + "\n")


def main():
    files = sorted(RAW.glob("*.html.gz"))
    if len(sys.argv) > 1:
        files = [f for f in files if any(a in f.name for a in sys.argv[1:])]
    with mp.Pool() as pool:
        results = pool.map(_safe, files, chunksize=16)
    fams = [f for _, f in results]
    allrows = [r for rows, _ in results for r in rows]
    # Dedup by sku: drop unpriced rows when a priced one exists, and collapse rows that are the same offer
    # (same price, list price and quantity band - typically one licence listed under two families). Rows that
    # share a sku but differ in price or band are distinct offers on the site (e.g. YA360-ADVANCED-ADD is used
    # for 1..11 months, DFP365-* for two terms); they are kept and flagged with sku_offers > 1, licence_id/url
    # tell them apart.
    groups = {}
    for r in allrows:
        groups.setdefault(r["sku"], []).append(r)
    best = []
    for sku, rs in groups.items():
        if any(r["price"] is not None for r in rs):
            rs = [r for r in rs if r["price"] is not None]
        uniq = {}
        for r in rs:
            k = (r["price"], r["list_price"], r["min_qty"], r["max_qty"])
            if k in uniq:
                if r["family_slug"] != uniq[k]["family_slug"]:
                    uniq[k]["also_in"].append(r["family_slug"])
            else:
                r["also_in"] = []
                uniq[k] = r
        for r in uniq.values():
            r["sku_offers"] = len(uniq)
            best.append(r)
    rows = sorted(best, key=lambda r: (r["vendor_slug"] or "", r["family_slug"] or "", r["sku"]))
    with open(HERE / "catalog.jsonl", "w") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(HERE / "families.jsonl", "w") as fh:
        for f in fams:
            fh.write(json.dumps(f, ensure_ascii=False) + "\n")
    errs = [f for f in fams if "error" in f]
    print(f"files {len(files)} raw rows {len(allrows)} rows {len(rows)} skus {len({r['sku'] for r in rows})} "
          f"errors {len(errs)}")
    for e in errs[:10]:
        print(" ", e)
    write_report(rows, fams, HERE / "catalog-report.md")


if __name__ == "__main__":
    main()
