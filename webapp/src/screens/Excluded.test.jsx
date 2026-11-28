import { describe, it, expect } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import { Excluded } from "./Excluded.jsx";

const nmcLot = { lot_id: 9, platform: "fixture", title: "Поставка серверов", url: "https://fixture.example/9",
  nmc: "2500000.00", kp_deadline: "2030-03-10T15:00:00Z", reason: "НМЦ 2 500 000 ₽ выше лимита 1 000 000 ₽",
  excluded_at: "2030-03-02T08:00:00Z", category: "nmc", category_label: "НМЦ больше лимита" };
const mspLot = { lot_id: 12, platform: "other", title: "Лицензии Astra Linux", url: "https://other.example/12",
  nmc: "90000.00", kp_deadline: "2030-03-11T15:00:00Z", reason: "закупка только для МСП",
  excluded_at: "2030-03-01T08:00:00Z", category: "msp", category_label: "Только МСП" };
const categories = (counts) => [["nmc", "НМЦ больше лимита"], ["deadline", "Дедлайн / не успеваем"], ["not_software", "Не ПО"],
  ["tender", "Конкурс, не КП"], ["msp", "Только МСП"], ["other", "Другое"]].map(([key, label]) => ({ key, label, count: counts[key] || 0 }));
const body = { total: 2, items: [nmcLot, mspLot], categories: categories({ nmc: 1, msp: 1 }) };

describe("Исключённые", () => {
  it("lists excluded lots with the reason", async () => {
    mockFetch({ "GET /api/excluded": { body } });
    renderAt("/excluded", "/excluded", <Excluded />);
    expect(await screen.findByText("Поставка серверов")).toBeInTheDocument();
    // only the category chip is shown; the full reason is its tooltip
    expect(screen.queryByText("НМЦ 2 500 000 ₽ выше лимита 1 000 000 ₽")).not.toBeInTheDocument();
    expect(screen.getByTitle("НМЦ 2 500 000 ₽ выше лимита 1 000 000 ₽")).toBeInTheDocument();
    expect(screen.getByText("2 500 000 ₽")).toBeInTheDocument();
  });

  it("drops a reason that only restates the category", async () => {
    mockFetch({ "GET /api/excluded": { body: { ...body, items: [{ ...mspLot, reason: "Только МСП." }] } } });
    renderAt("/excluded", "/excluded", <Excluded />);
    const cell = (await screen.findByText("Только МСП", { selector: ".reason-cat" })).closest("td");
    expect(within(cell).getAllByText(/Только МСП/i)).toHaveLength(1);
  });

  it("filters by a category chip with counts", async () => {
    const { calls } = mockFetch({ "GET /api/excluded": (call) => ({ body: call.search.includes("category=msp")
      ? { total: 1, items: [mspLot], categories: body.categories } : body }) });
    renderAt("/excluded", "/excluded", <Excluded />);
    await screen.findByText("Поставка серверов");
    const chips = screen.getByRole("group", { name: "Причина исключения" });
    expect(within(chips).getByRole("button", { name: "Все 2" })).toHaveAttribute("aria-pressed", "true");
    expect(within(chips).queryByRole("button", { name: /Дедлайн/ })).toBeNull(); // empty categories are hidden
    await userEvent.click(within(chips).getByRole("button", { name: "Только МСП 1" }));
    expect(await screen.findByText("Лицензии Astra Linux")).toBeInTheDocument();
    expect(screen.queryByText("Поставка серверов")).toBeNull();
    expect(calls.at(-1).search).toBe("?category=msp");
    expect(within(chips).getByRole("button", { name: "Только МСП 1" })).toHaveAttribute("aria-pressed", "true");
  });

  it("returns a lot to the deals after an inline confirm", async () => {
    let restored = false;
    const { calls } = mockFetch({
      "GET /api/excluded": () => ({ body: restored ? { total: 1, items: [mspLot], categories: categories({ msp: 1 }) } : body }),
      "POST /api/lots/9/restore": () => { restored = true; return { body: { lot_id: 9, stage: "collected", deal_id: null, restored: true } }; },
    });
    renderAt("/excluded", "/excluded", <Excluded />);
    const row = (await screen.findByText("Поставка серверов")).closest("tr");
    await userEvent.click(within(row).getByRole("button", { name: "Вернуть в сделки" }));
    expect(calls.some((c) => c.method === "POST")).toBe(false); // the first click only asks
    await userEvent.click(within(row).getByRole("button", { name: "Отмена" }));
    expect(within(row).getByRole("button", { name: "Вернуть в сделки" })).toBeInTheDocument();

    await userEvent.click(within(row).getByRole("button", { name: "Вернуть в сделки" }));
    await userEvent.click(within(row).getByRole("button", { name: "Да, вернуть" }));
    expect(await screen.findByRole("status")).toHaveTextContent("«Поставка серверов» возвращена в сделки");
    expect(calls.filter((c) => c.method === "POST").map((c) => c.path)).toEqual(["/api/lots/9/restore"]);
    expect(screen.queryByText("Поставка серверов", { selector: "a" })).toBeNull();
  });

  it("shows a failed restore", async () => {
    mockFetch({ "GET /api/excluded": { body },
      "POST /api/lots/9/restore": { status: 409, body: { detail: "лот не исключён" } } });
    renderAt("/excluded", "/excluded", <Excluded />);
    const row = (await screen.findByText("Поставка серверов")).closest("tr");
    await userEvent.click(within(row).getByRole("button", { name: "Вернуть в сделки" }));
    await userEvent.click(within(row).getByRole("button", { name: "Да, вернуть" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent("лот не исключён");
  });

  it("explains an empty list", async () => {
    mockFetch({ "GET /api/excluded": { body: { total: 0, items: [], categories: categories({}) } } });
    renderAt("/excluded", "/excluded", <Excluded />);
    expect(await screen.findByText(/Исключённых лотов нет/)).toBeInTheDocument();
  });
});
