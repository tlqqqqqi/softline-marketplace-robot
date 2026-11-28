import { describe, it, expect } from "vitest";
import { screen, within } from "@testing-library/react";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import { Stats } from "./Stats.jsx";

const body = { since: "2030-03-01T00:00:00Z", funnel: { scanned: 1200, software: 140, qualified: 31, five_of_five: 7, kp: 5 },
  per_platform: [{ platform: "fixture", title: "Тестовая площадка", runs: 12, found: 300, new: 40, deals: 6, last_ok_at: "2030-03-02T08:00:00Z" }],
  value_nmc: "4200000.00", value_margin: "510000.00", llm_calls: 88, llm_cost_usd: "1.37" };

describe("Статистика", () => {
  it("shows the funnel, per-platform table and value", async () => {
    mockFetch({ "GET /api/stats": { body } });
    renderAt("/stats", "/stats", <Stats />);
    const funnel = await screen.findByRole("region", { name: "Воронка" });
    expect(within(funnel).getByText("1 200")).toBeInTheDocument();
    expect(within(funnel).getByText("5/5")).toBeInTheDocument();
    const row = screen.getByText("Тестовая площадка").closest("tr");
    expect(within(row).getByText("300")).toBeInTheDocument();
    const value = screen.getByRole("region", { name: "Ценность" });
    expect(within(value).getByText("4 200 000 ₽")).toBeInTheDocument();
    expect(within(value).getByText("$1.37")).toBeInTheDocument();
  });
  it("draws no bar for an empty funnel step and says a platform never succeeded", async () => {
    mockFetch({ "GET /api/stats": { body: { ...body, funnel: { ...body.funnel, five_of_five: 0 },
      per_platform: [{ ...body.per_platform[0], last_ok_at: null }] } } });
    renderAt("/stats", "/stats", <Stats />);
    const funnel = await screen.findByRole("region", { name: "Воронка" });
    const step = within(funnel).getByText("5/5").closest("li");
    expect(step.querySelector(".funnel-bar > span").style.width).toBe("0%");
    const row = screen.getByText("Тестовая площадка").closest("tr");
    expect(within(row).getByText("ещё не было")).toBeInTheDocument();
  });
});
