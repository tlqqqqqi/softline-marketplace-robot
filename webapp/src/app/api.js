export class ApiError extends Error {
  constructor(status, body) {
    super(body && typeof body.detail === "string" ? body.detail : "HTTP " + status);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

// Called on a 401 from any request (the shell sends the user to /login).
let unauthorized = null;
export function onUnauthorized(fn) { unauthorized = fn; return () => { if (unauthorized === fn) unauthorized = null; }; }

export async function request(method, path, { body } = {}) {
  const headers = { Accept: "application/json" };
  if (method !== "GET") headers["X-Requested-With"] = "fetch";
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(path, { method, headers, credentials: "same-origin", body: body === undefined ? undefined : JSON.stringify(body) });
  let data = null;
  if (res.status !== 204 && (res.headers.get("Content-Type") || "").includes("json")) {
    try { data = await res.json(); } catch { data = null; }
  }
  if (!res.ok) {
    if (res.status === 401 && unauthorized) unauthorized();
    throw new ApiError(res.status, data);
  }
  return data;
}

export const api = {
  login: (login, password) => request("POST", "/api/login", { body: { login, password } }),
  deals: (fit) => request("GET", "/api/deals" + (fit ? "?fit=" + fit : "")),
  deal: (id) => request("GET", "/api/deals/" + id),
  // lines: [{ position, unit_price?, qty?, vat_rate? ("0.22" | "exempt") }], only the changed fields.
  // baseRevision: the quote revision the manager edited; the API answers 409 when it is no longer the latest.
  editPrices: (id, lines, baseRevision) => request("PATCH", "/api/deals/" + id + "/prices", {
    body: baseRevision == null ? { lines } : { lines, base_revision: baseRevision },
  }),
  buildKp: (id) => request("POST", "/api/deals/" + id + "/kp"),
  createDraft: (id) => request("POST", "/api/deals/" + id + "/kp/draft"),
  excluded: (category) => request("GET", "/api/excluded" + (category ? "?category=" + encodeURIComponent(category) : "")),
  restoreLot: (lotId) => request("POST", "/api/lots/" + lotId + "/restore"),
  // body: { reason: "not_ours" | "no_time" | "unprofitable" | "other", note? } -> «Убрано вручную» in the archive
  dismissDeal: (id, body) => request("POST", "/api/deals/" + id + "/dismiss", { body }),
  stats: () => request("GET", "/api/stats"),
  platforms: () => request("GET", "/api/platforms"),
  settings: () => request("GET", "/api/settings"),
  saveSettings: (s) => request("PUT", "/api/settings", { body: s }),
  testMail: () => request("POST", "/api/mail/test"),
  testTelegram: () => request("POST", "/api/telegram/test"),
  telegramBot: () => request("GET", "/api/telegram/bot"),
  me: () => request("GET", "/api/me"),
  logout: () => request("POST", "/api/logout"),
};

export const EXPORT_URL = "/api/export.xlsx";
