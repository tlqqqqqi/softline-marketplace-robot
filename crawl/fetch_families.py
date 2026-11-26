"""Download all store.softline.ru family pages (raw HTML, gzip) for later parsing. Resumable."""
import asyncio, gzip, re, time, sys
from pathlib import Path
import httpx

OUT = Path(__file__).parent / "raw" / "families"; OUT.mkdir(parents=True, exist_ok=True)
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"}
CONC = int(sys.argv[1]) if len(sys.argv) > 1 else 6

async def main():
    async with httpx.AsyncClient(headers=UA, timeout=60, follow_redirects=True) as c:
        xml = (await c.get("https://store.softline.ru/sitemaps/families.xml")).text
        if "<loc>" not in xml:
            idx = (await c.get("https://store.softline.ru/https-sitemap.xml")).text
            fam = [u for u in re.findall(r"<loc>\s*([^<\s]+)", idx) if "famil" in u][0]
            xml = (await c.get(fam)).text
        urls = re.findall(r"<loc>\s*([^<\s]+)", xml)
        todo = [u for u in urls if not (OUT / (re.sub(r"\W+", "_", u.split("softline.ru/")[-1]) + ".html.gz")).exists()]
        print(f"{len(urls)} families, {len(todo)} to fetch, conc={CONC}", flush=True)
        sem = asyncio.Semaphore(CONC); done = errs = 0; t0 = time.time(); backoff = 0
        async def one(u):
            nonlocal done, errs, backoff
            async with sem:
                if backoff: await asyncio.sleep(backoff)
                try:
                    r = await c.get(u)
                    if r.status_code in (429, 503) or r.status_code >= 500:
                        errs += 1; backoff = min(30, backoff * 2 or 2); return
                    backoff = max(0, backoff - 1)
                    (OUT / (re.sub(r"\W+", "_", u.split("softline.ru/")[-1]) + ".html.gz")).write_bytes(gzip.compress(r.content))
                except httpx.HTTPError:
                    errs += 1
                done += 1
                if done % 250 == 0:
                    el = time.time() - t0
                    print(f"{done}/{len(todo)} {done/el:.1f} req/s errs={errs} eta {(len(todo)-done)/(done/el)/60:.0f} min", flush=True)
                if errs > 200:
                    raise SystemExit("too many errors, stopping")
        await asyncio.gather(*(one(u) for u in todo))
        print(f"done {done} in {(time.time()-t0)/60:.1f} min, errs={errs}", flush=True)

asyncio.run(main())
