import { describe, it, expect } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import detail from "../fixtures/deal_detail.json";
import { Deal } from "./Deal.jsx";

const mount = () => renderAt("/deals/1", "/deals/:id", <Deal />);

describe("Сделка", () => {
  it("shows facts with evidence quotes, source link and «не раскрыто» for nulls", async () => {
    mockFetch({ "GET /api/deals/1": { body: detail } });
    mount();
    expect(await screen.findByRole("heading", { name: /Kaspersky Endpoint Security/ })).toBeInTheDocument();
    const facts = screen.getByRole("region", { name: "Условия" });
    expect(within(facts).getByText("Требования")).toBeInTheDocument();
    expect(within(facts).getAllByText("не раскрыто").length).toBeGreaterThan(0);
    expect(within(facts).getAllByText(/Оплата в течение 7 рабочих дней/).length).toBeGreaterThan(1);
    expect(screen.getByRole("link", { name: /Открыть на площадке/ })).toHaveAttribute("href", "https://fixture.example/lots/FX-1001");
  });

  it("shows criteria C1-C5 with states and reasons", async () => {
    mockFetch({ "GET /api/deals/1": { body: { ...detail, criteria: detail.criteria.map((c) => c.code === "C2" ? { ...c, state: "unknown", why: "Договор не приложен" } : c) } } });
    mount();
    const crit = await screen.findByRole("region", { name: "Критерии 5/5" });
    const c2 = within(crit).getByText("Формат договора").closest("li");
    expect(within(c2).getByText("не раскрыто")).toBeInTheDocument();
    expect(within(c2).getByText("Договор не приложен")).toBeInTheDocument();
    const c1 = within(crit).getByText("Оплата").closest("li");
    expect(within(c1).getByText("да")).toBeInTheDocument();
  });

  it("shows the matched offer with confidence, margin and headroom", async () => {
    const d = structuredClone(detail);
    d.items[0].match.needs_check = true;
    mockFetch({ "GET /api/deals/1": { body: d } });
    mount();
    const items = await screen.findByRole("region", { name: "Позиции" });
    expect(within(items).getByText("KL4867RAQFR")).toBeInTheDocument();
    expect(within(items).getByText("93%")).toBeInTheDocument();
    expect(within(items).getByText("проверить")).toBeInTheDocument();
    const m = screen.getByRole("region", { name: "Маржа" });
    expect(within(m).getByText("27 000 ₽")).toBeInTheDocument();
    expect(within(m).getByText("133 875 ₽")).toBeInTheDocument();
    expect(within(m).getAllByText("оценка").length).toBeGreaterThan(0);
  });

  it("edits a unit price into a new revision and offers the files", async () => {
    const rev2 = { ...detail.quote, id: 2, revision: 2, source: "manager", total_ex_vat: "150000.00", total_with_vat: "150000.00",
      files: [{ kind: "docx", url: "/api/files/kp/1/2.docx", size_bytes: 20000 }, { kind: "pdf", url: "/api/files/kp/1/2.pdf", size_bytes: 40000 }] };
    const { calls } = mockFetch({ "GET /api/deals/1": { body: detail }, "PATCH /api/deals/1/prices": { body: rev2 } });
    const user = userEvent.setup();
    mount();
    const kp = await screen.findByRole("region", { name: "КП" });
    expect(within(kp).getByText(/Ревизия 1/)).toBeInTheDocument();
    expect(within(kp).getByRole("link", { name: /DOCX/ })).toHaveAttribute("href", "/api/files/kp/1/1.docx");
    const input = screen.getByLabelText("Цена за единицу, позиция 1");
    await user.clear(input);
    await user.type(input, "3000");
    await user.click(screen.getByRole("button", { name: "Сохранить цены" }));
    expect(calls.find((c) => c.method === "PATCH").body).toEqual({ lines: [{ position: 0, unit_price: "3000" }] });
    expect(await within(kp).findByText(/Ревизия 2/)).toBeInTheDocument();
    expect(within(kp).getByRole("link", { name: /PDF/ })).toHaveAttribute("href", "/api/files/kp/1/2.pdf");
    expect(within(kp).getAllByText("150 000 ₽").length).toBe(2);
  });

  it("builds a КП when there is none", async () => {
    const { calls } = mockFetch({ "GET /api/deals/1": { body: { ...detail, quote: null, kp_status: "none" } }, "POST /api/deals/1/kp": { body: detail.quote } });
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "Сформировать КП" }));
    expect(calls.some((c) => c.method === "POST" && c.path === "/api/deals/1/kp")).toBe(true);
    expect(await screen.findByText(/Ревизия 1/)).toBeInTheDocument();
  });
});
