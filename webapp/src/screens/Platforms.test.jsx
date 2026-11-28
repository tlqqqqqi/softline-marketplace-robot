import { describe, it, expect } from "vitest";
import { screen, within } from "@testing-library/react";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import { Platforms } from "./Platforms.jsx";

const body = [
  { name: "fixture", title: "Тестовая площадка", transport: "direct", enabled: true, last_run_at: "2030-03-02T08:00:00Z",
    last_ok_at: "2030-03-02T08:00:00Z", last_error: null, lots_total: 300, lots_24h: 12,
    last_run: { status: "ok", started_at: "2030-03-02T08:00:00Z", found: 25, new: 3, changed: 1, errors: 0, duration_ms: 4200 } },
  { name: "gov", title: "Госплощадка", transport: "gov", enabled: false, last_run_at: null, last_ok_at: null,
    last_error: "Нет доступа через прокси", lots_total: 0, lots_24h: 0, last_run: null },
];

describe("Площадки", () => {
  it("shows last run activity and why a platform is inactive", async () => {
    mockFetch({ "GET /api/platforms": { body } });
    renderAt("/platforms", "/platforms", <Platforms />);
    const ok = (await screen.findByText("Тестовая площадка")).closest("tr");
    expect(within(ok).getByText("25")).toBeInTheDocument();
    expect(within(ok).getByText("02.03.2030 11:00")).toBeInTheDocument();
    const off = screen.getByText("Госплощадка").closest("tr");
    expect(within(off).getByText("выключена")).toBeInTheDocument();
    expect(within(off).getByText("Нет доступа через прокси")).toBeInTheDocument();
  });
  it("says a platform has not run yet instead of «не раскрыто», and names both lot counts", async () => {
    mockFetch({ "GET /api/platforms": { body } });
    renderAt("/platforms", "/platforms", <Platforms />);
    const off = (await screen.findByText("Госплощадка")).closest("tr");
    expect(within(off).getByText("ещё не запускалась")).toBeInTheDocument();
    expect(within(off).queryByText("не раскрыто")).toBeNull();
    expect(screen.getByRole("columnheader", { name: "Лотов всего / за 24 ч" })).toBeInTheDocument();
  });
});
