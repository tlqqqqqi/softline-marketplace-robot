import { request } from "./api.js";

// The read-only showcase API (same login as the rest of /api; 401 without it): reference lots only, else 404.
export const publicApi = {
  deals: () => request("GET", "/api/public/deals"),
  deal: (id) => request("GET", "/api/public/deals/" + encodeURIComponent(id)),
  me: () => request("GET", "/api/me"),
};
