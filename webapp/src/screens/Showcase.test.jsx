import { describe, it, expect } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { render } from "@testing-library/react";
import { mockFetch } from "../test/fetchMock.js";
import detail from "../fixtures/deal_detail.json";
import deals from "../fixtures/deals.json";
import { App } from "../app/App.jsx";

const ME = { "GET /api/me": { body: { login: "jury" } } };

const CRITERIA = ["Оплата", "Формат договора", "Сложность ТЗ", "Время на подготовку", "Есть в каталоге"]
  .map((title, i) => ({ code: "C" + (i + 1), title, state: i === 1 ? "unknown" : "pass", why: i === 1 ? "договор платформы" : "ok", evidence: null }));
const item = { ...deals.items[0], retro: true, margin: null, criteria: CRITERIA };
const pubDetail = {
  ...detail, retro: true, margin: null,
  margin_detail: { ...detail.margin_detail, cost_ex_vat: null, margin: null, margin_pct: null, discount_pct: null },
  quote: { ...detail.quote, files: detail.quote.files.map((f, i) => ({ ...f, url: "/api/public/files/" + (i + 1) })) },
  docs_read: { state: "ok", docs: [], facts: [], risks: [] },
};

const at = (path) => render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);

describe("Идеальные заявки", () => {
  it("lists reference deals with fit, criteria states and the retro note", async () => {
    const { calls } = mockFetch({ ...ME, "GET /api/public/deals": { body: { items: [item], total: 1, min_fit: 0 } } });
    at("/ideal");
    const card = (await screen.findByRole("link", { name: /Kaspersky Endpoint Security/ })).closest("article");
    expect(within(card).getByText("5/5")).toBeInTheDocument();
    expect(within(card).getByText("ООО «Пример-Логистик»")).toBeInTheDocument();
    expect(within(card).getByText("184 500 ₽")).toBeInTheDocument();
    expect(within(card).getByText("договор платформы")).toBeInTheDocument();
    expect(within(card).getByText(/ретро/)).toBeInTheDocument();
    expect(screen.getByText(/прошедшие закупки/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Открыть рабочий продукт" })).toHaveAttribute("href", "/deals");
    // no private screens in the public header
    expect(screen.queryByRole("link", { name: "Настройки" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Excel" })).toBeNull();
    expect(calls.every((c) => c.path === "/api/me" || c.path.startsWith("/api/public/"))).toBe(true);
  });

  it("explains an empty showcase", async () => {
    mockFetch({ ...ME, "GET /api/public/deals": { body: { items: [], total: 0, min_fit: 0 } } });
    at("/ideal");
    expect(await screen.findByText(/пока нет/)).toBeInTheDocument();
  });

  it("opens a reference deal read-only: КП files to download, no edits, no actions", async () => {
    const { calls } = mockFetch({ ...ME, "GET /api/public/deals/1": { body: pubDetail } });
    at("/ideal/1");
    expect(await screen.findByRole("heading", { name: /Kaspersky Endpoint Security/ })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Критерии 5/5" })).toBeInTheDocument();
    const items = screen.getByRole("region", { name: "Позиции" });
    expect(within(items).getByText("KL4867RAQFR")).toBeInTheDocument();
    expect(screen.queryAllByRole("textbox")).toHaveLength(0);
    expect(screen.queryAllByRole("combobox")).toHaveLength(0);
    expect(screen.queryByRole("button", { name: /Сохранить цены|КП|Прочитать/ })).toBeNull();
    expect(screen.queryByRole("region", { name: "Маржа" })).toBeNull();
    const kp = screen.getByRole("region", { name: "КП" });
    expect(within(kp).getByRole("link", { name: /Скачать PDF/ })).toHaveAttribute("href", "/api/public/files/2");
    expect(within(kp).getByText(/Итого с НДС/)).toBeInTheDocument();
    for (const a of screen.getAllByRole("link", { name: "Идеальные заявки" })) expect(a).toHaveAttribute("href", "/ideal");
    expect(screen.queryByRole("link", { name: "Сделки" })).toBeNull();
    expect(calls.every((c) => c.path === "/api/me" || c.path.startsWith("/api/public/"))).toBe(true);
  });

  it("a non-reference id reads as not found", async () => {
    mockFetch({ ...ME });
    at("/ideal/77");
    expect(await screen.findByText(/не найдена/)).toBeInTheDocument();
  });

  it("goes to the working product from the showcase header", async () => {
    mockFetch({ ...ME, "GET /api/public/deals": { body: { items: [], total: 0, min_fit: 0 } }, "GET /api/deals": { body: deals } });
    const user = userEvent.setup();
    at("/ideal");
    await user.click(await screen.findByRole("link", { name: "Открыть рабочий продукт" }));
    expect(await screen.findByRole("heading", { name: "Сделки" })).toBeInTheDocument();
  });
});

describe("Маршруты", () => {
  it("opens the start page at / and the deal list at /deals", async () => {
    mockFetch({ ...ME, "GET /api/deals": { body: deals } });
    at("/");
    expect(await screen.findByRole("link", { name: /Идеальные заявки/ })).toBeInTheDocument();
  });

  it("keeps the private list under /deals with its nav", async () => {
    mockFetch({ "GET /api/deals": { body: deals } });
    at("/deals");
    expect(await screen.findByRole("heading", { name: "Сделки" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Сделки" })).toHaveAttribute("href", "/deals");
  });

  it("an old deal link still opens the deal", async () => {
    mockFetch({ "GET /api/deals/1": { body: detail } });
    at("/deals/1");
    expect(await screen.findByRole("heading", { name: /Kaspersky Endpoint Security/ })).toBeInTheDocument();
    for (const a of screen.getAllByRole("link", { name: "Сделки" })) expect(a).toHaveAttribute("href", "/deals");
  });

  it("an unknown private path lands on the deal list", async () => {
    mockFetch({ "GET /api/deals": { body: deals } });
    at("/whatever");
    expect(await screen.findByRole("heading", { name: "Сделки" })).toBeInTheDocument();
  });
});
