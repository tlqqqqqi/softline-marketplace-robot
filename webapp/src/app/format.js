// Money and quantities arrive as decimal strings; null means «не раскрыто».
export const UNKNOWN = "не раскрыто";

export function money(v, currency = "RUB") {
  if (v === null || v === undefined || v === "") return UNKNOWN;
  const n = Number(v);
  if (!Number.isFinite(n)) return UNKNOWN;
  const frac = Math.round(n * 100) % 100 !== 0;
  const s = n.toLocaleString("ru-RU", { minimumFractionDigits: frac ? 2 : 0, maximumFractionDigits: 2 }).replace(/ /g, " ");
  return s + (currency === "RUB" || !currency ? " ₽" : " " + currency);
}

export function qty(v) {
  if (v === null || v === undefined) return UNKNOWN;
  return Number(v).toLocaleString("ru-RU", { maximumFractionDigits: 3 }).replace(/ /g, " ");
}

export function pct(v) {
  if (v === null || v === undefined) return UNKNOWN;
  return Number(v).toLocaleString("ru-RU", { maximumFractionDigits: 1 }) + "%";
}

// Deadline countdown from hours left: «7 д 7 ч», «5 ч», «истёк».
export function countdown(hours) {
  if (hours === null || hours === undefined) return UNKNOWN;
  if (hours <= 0) return "истёк";
  const h = Math.floor(hours);
  const d = Math.floor(h / 24);
  if (d === 0) return h === 0 ? "< 1 ч" : h + " ч";
  return d + " д " + (h % 24) + " ч";
}

export function urgency(hours) {
  if (hours === null || hours === undefined) return "";
  if (hours < 24) return "bad";
  if (hours < 72) return "warn";
  return "";
}

// ISO UTC -> «10.03.2030 18:00» in Moscow time.
export function mskTime(iso) {
  if (!iso) return UNKNOWN;
  const d = new Date(iso);
  return d.toLocaleString("ru-RU", { timeZone: "Europe/Moscow", day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" }).replace(",", "");
}

export function kb(bytes) { return Math.max(1, Math.round(bytes / 1024)) + " КБ"; }
