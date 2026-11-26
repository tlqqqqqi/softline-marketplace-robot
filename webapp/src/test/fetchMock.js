import { vi } from "vitest";

// Route table keyed by "METHOD /path" (query string ignored). A value is {status, body} or a
// function (call) => spec. Unknown routes answer 404.
export function mockFetch(routes) {
  const calls = [];
  const fn = vi.fn(async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    const u = new URL(url, "http://localhost");
    const call = { method, path: u.pathname, search: u.search, body: init.body ? JSON.parse(init.body) : undefined };
    calls.push(call);
    let spec = routes[method + " " + u.pathname];
    if (typeof spec === "function") spec = await spec(call);
    if (!spec) spec = { status: 404, body: { detail: "not_found" } };
    return new Response(spec.body === undefined ? null : JSON.stringify(spec.body), {
      status: spec.status || 200, headers: { "Content-Type": "application/json" },
    });
  });
  globalThis.fetch = fn;
  return { calls, fn };
}
