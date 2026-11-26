import { describe, it, expect } from "vitest";
import { screen } from "@testing-library/react";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import { Excluded } from "./Excluded.jsx";

const body = { total: 1, items: [{ lot_id: 9, platform: "fixture", title: "Поставка серверов", url: "https://fixture.example/9",
  nmc: "2500000.00", kp_deadline: "2030-03-10T15:00:00Z", reason: "НМЦ выше 1 млн ₽", excluded_at: "2030-03-02T08:00:00Z" }] };

describe("Исключённые", () => {
  it("lists excluded lots with the reason", async () => {
    mockFetch({ "GET /api/excluded": { body } });
    renderAt("/excluded", "/excluded", <Excluded />);
    expect(await screen.findByText("Поставка серверов")).toBeInTheDocument();
    expect(screen.getByText("НМЦ выше 1 млн ₽")).toBeInTheDocument();
    expect(screen.getByText("2 500 000 ₽")).toBeInTheDocument();
  });
  it("explains an empty list", async () => {
    mockFetch({ "GET /api/excluded": { body: { total: 0, items: [] } } });
    renderAt("/excluded", "/excluded", <Excluded />);
    expect(await screen.findByText(/Исключённых лотов нет/)).toBeInTheDocument();
  });
});
