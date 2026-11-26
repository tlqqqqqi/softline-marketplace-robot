"""Probe store.softline.ru: count sitemap URLs and time page fetches to estimate a full crawl."""
import asyncio, re, time, random, statistics
import httpx

BASE = "https://store.softline.ru"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"}

def locs(xml): return re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml)

async def main():
    async with httpx.AsyncClient(headers=UA, timeout=30, follow_redirects=True, http2=False) as c:
        t = time.time(); r = await c.get(f"{BASE}/https-sitemap.xml"); print("index", r.status_code, round(time.time()-t, 2), "s")
        maps = locs(r.text); print("child sitemaps:", len(maps))
        counts, urls = {}, {"fam": [], "sku": []}
        for m in maps:
            rr = await c.get(m); u = locs(rr.text); counts[m.rsplit('/',1)[-1]] = len(u)
            if "famil" in m: urls["fam"] += u
            if "softwareProduct" in m: urls["sku"] += u
        for k, v in counts.items(): print(f"  {k}: {v}")
        print("families", len(urls["fam"]), "sku pages", len(urls["sku"]))
        for kind, conc in (("fam", 1), ("sku", 1), ("sku", 8)):
            sample = random.sample(urls[kind], 24)
            sem = asyncio.Semaphore(conc); lat, codes, sizes = [], [], []
            async def one(u):
                async with sem:
                    t0 = time.time(); rr = await c.get(u); lat.append(time.time()-t0); codes.append(rr.status_code); sizes.append(len(rr.content))
            t0 = time.time(); await asyncio.gather(*(one(u) for u in sample)); wall = time.time()-t0
            rps = len(sample)/wall
            print(f"{kind} conc={conc}: {rps:.1f} req/s, p50 {statistics.median(lat):.2f}s, max {max(lat):.2f}s, "
                  f"codes {sorted(set(codes))}, avg {statistics.mean(sizes)/1024:.0f} KB")

asyncio.run(main())
