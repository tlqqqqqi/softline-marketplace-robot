import { request } from "./api.js";

// The public, read-only showcase API (no session): reference lots only, anything else is 404.
export const publicApi = {
  deals: () => request("GET", "/api/public/deals"),
  deal: (id) => request("GET", "/api/public/deals/" + encodeURIComponent(id)),
  me: () => request("GET", "/api/me"),
};
