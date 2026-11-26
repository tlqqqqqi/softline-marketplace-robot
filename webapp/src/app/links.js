// External links come from scraped platforms: only absolute http(s) URLs become clickable.
export function safeHref(url) {
  if (typeof url !== "string") return null;
  const s = url.trim();
  if (!/^https?:\/\//i.test(s)) return null;
  try { new URL(s); } catch { return null; }
  return s;
}
