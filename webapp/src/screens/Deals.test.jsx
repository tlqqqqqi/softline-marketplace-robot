import { describe, it, expect } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route } from "react-router";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import deals from "../fixtures/deals.json";
import { Deals } from "./Deals.jsx";

const mount = () => renderAt("/", "/", <Deals />, <Route path="/deals/:id" element={<div>deal page</div>} />);

describe("Сделки", () => {
  it("lists ranked deals with fit, НМЦ, countdown, margin and platform", async () => {
    mockFetch({ "GET /api/deals": { body: deals } });
    mount();
    const row = (await screen.findByText(/Kaspersky Endpoint Security/)).closest("tr");
    const r = within(row);
    expect(r.getByText("5/5")).toBeInTheDocument();
    expect(r.getByText("ООО «Пример-Логистик»")).toBeInTheDocument();
    expect(r.getByText("184 500 ₽")).toBeInTheDocument();
    expect(r.getByText("7 д 7 ч")).toBeInTheDocument();
    expect(r.getByText("23 625 ₽")).toBeInTheDocument();
    expect(r.getByText("Тестовая площадка (fixture)")).toBeInTheDocument();
    expect(r.getByText(/Постоплата 7 р.д./)).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Причина" })).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "Оплата" })).toBeNull();
    const second = (await screen.findByText(/Dr.Web/)).closest("tr");
    expect(within(second).getByText("проверить")).toBeInTheDocument();
  });

  it("asks the API with the chosen fit filter and searches locally", async () => {
    const { calls } = mockFetch({ "GET /api/deals": { body: deals } });
    const user = userEvent.setup();
    mount();
    await screen.findByText(/Kaspersky/);
    expect(calls.at(-1).search).toBe("?fit=5,4,3");
    expect(screen.getByRole("button", { name: "4/5" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "2/5" })).toHaveAttribute("aria-pressed", "false");
    await user.click(screen.getByRole("button", { name: "4/5" }));
    expect(calls.at(-1).search).toBe("?fit=5,3");
    await user.click(screen.getByRole("button", { name: "0/5" }));
    expect(calls.at(-1).search).toBe("?fit=5,3,0");
    await user.click(screen.getByRole("button", { name: "4/5" }));
    expect(calls.at(-1).search).toBe("?fit=5,4,3,0");
    await user.type(screen.getByRole("searchbox"), "ред ос");
    expect(screen.queryByText(/Kaspersky/)).not.toBeInTheDocument();
    expect(screen.getByText(/Dr.Web/)).toBeInTheDocument();
  });

  it("reads the fit selection from the URL so a reload keeps it", async () => {
    const { calls } = mockFetch({ "GET /api/deals": { body: deals } });
    renderAt("/?fit=2,1", "/", <Deals />);
    await screen.findByText(/Kaspersky/);
    expect(calls.at(-1).search).toBe("?fit=2,1");
    expect(screen.getByRole("button", { name: "5/5" })).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: "2/5" })).toHaveAttribute("aria-pressed", "true");
  });

  it("marks a retro deal with a badge, live deals have none", async () => {
    mockFetch({ "GET /api/deals": { body: deals } });
    mount();
    const retro = (await screen.findByText(/Dr.Web/)).closest("tr");
    expect(within(retro).getByText("ретро")).toBeInTheDocument();
    const live = screen.getByText(/Kaspersky Endpoint Security/).closest("tr");
    expect(within(live).queryByText("ретро")).toBeNull();
  });

  it("opens a deal on click", async () => {
    mockFetch({ "GET /api/deals": { body: deals } });
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("link", { name: /Kaspersky/ }));
    expect(await screen.findByText("deal page")).toBeInTheDocument();
  });

  it("shows the legend line above the table", async () => {
    mockFetch({ "GET /api/deals": { body: deals } });
    mount();
    await screen.findByText(/Kaspersky/);
    expect(screen.getByText(/сколько из 5 условий Softline выполнено/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Подробнее" })).toBeInTheDocument();
  });

  it("opens a popover with the 5 criteria from the badge, closes on Esc and outside click", async () => {
    mockFetch({ "GET /api/deals": { body: deals } });
    const user = userEvent.setup();
    mount();
    const row = (await screen.findByText(/Dr.Web/)).closest("tr");
    const badge = within(row).getByRole("button", { name: /из 5/ });
    expect(badge).toHaveAttribute("aria-expanded", "false");
    await user.click(badge);
    expect(badge).toHaveAttribute("aria-expanded", "true");
    const pop = screen.getByRole("dialog", { name: /условий выполнено/ });
    expect(within(pop).getAllByRole("listitem")).toHaveLength(5);
    expect(within(pop).getByText("Предоплата 30%")).toBeInTheDocument();
    expect(within(pop).getByText("−")).toBeInTheDocument();
    expect(within(pop).getByText("?")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    await user.click(badge);
    await user.click(screen.getByRole("heading", { name: "Сделки" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("opens the «Как считаем» modal with real settings, closes by × and Esc, list stays", async () => {
    const settings = { fit_threshold: 4, default_discount_pct: "15", vendor_discounts: {},
      weights: { criteria: "0.5", margin: "0.35", urgency: "0.15" }, mail_recipients: [], mail_configured: false };
    mockFetch({ "GET /api/deals": { body: deals }, "GET /api/settings": { body: settings } });
    const user = userEvent.setup();
    mount();
    await screen.findByText(/Kaspersky/);
    await user.type(screen.getByRole("searchbox"), "ред ос");
    const more = screen.getByRole("button", { name: "Подробнее" });
    await user.click(more);
    const dlg = screen.getByRole("dialog", { name: "Как считаем x/5" });
    expect(dlg).toHaveAttribute("aria-modal", "true");
    expect(await within(dlg).findByText(/0,5 × x\/5 \+ 0,35 × маржа \+ 0,15 × срочность/)).toBeInTheDocument();
    expect(within(dlg).getByText(/скидкой вендора 15%/)).toBeInTheDocument();
    expect(within(dlg).getByText(/НМЦ до 1 млн ₽/)).toBeInTheDocument();
    await user.click(within(dlg).getByRole("button", { name: "Закрыть" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(more).toHaveFocus();
    expect(screen.getByRole("searchbox")).toHaveValue("ред ос");
    expect(screen.getByText(/Dr.Web/)).toBeInTheDocument();
    await user.click(more);
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText(/Dr.Web/)).toBeInTheDocument();
  });

  it("opens a deal with the list filters for the way back", async () => {
    mockFetch({ "GET /api/deals": { body: deals } });
    const user = userEvent.setup();
    const { MemoryRouter, Route, Routes, useLocation } = await import("react-router");
    const { render } = await import("@testing-library/react");
    function Probe() { const l = useLocation(); return <div>from {l.state?.from}</div>; }
    render(<MemoryRouter initialEntries={["/deals?fit=5,4"]}><Routes>
      <Route path="/deals" element={<Deals />} /><Route path="/deals/:id" element={<Probe />} /></Routes></MemoryRouter>);
    await user.click(await screen.findByRole("link", { name: /Kaspersky Endpoint Security/ }));
    expect(await screen.findByText("from ?fit=5%2C4")).toBeInTheDocument();
  });

  it("removes a deal from the list with «Убрать в архив»", async () => {
    const { calls } = mockFetch({ "GET /api/deals": { body: deals },
      "POST /api/deals/1/dismiss": { body: { lot_id: 1, deal_id: 1, dismissed: true } } });
    const user = userEvent.setup();
    mount();
    const row = (await screen.findByText(/Kaspersky Endpoint Security/)).closest("tr");
    await user.click(within(row).getByRole("button", { name: "Убрать в архив" }));
    await user.selectOptions(within(row).getByRole("combobox", { name: "Причина" }), "Не наш профиль");
    await user.click(within(row).getByRole("button", { name: "Убрать" }));
    expect(calls.filter((c) => c.method === "POST").map((c) => [c.path, c.body])).toEqual([["/api/deals/1/dismiss", { reason: "not_ours" }]]);
    await waitFor(() => expect(screen.queryByText(/Kaspersky Endpoint Security/)).toBeNull());
    expect(screen.getByText(/Dr.Web/)).toBeInTheDocument();
  });

  it("two dismissals in flight at once both stay removed", async () => {
    let release;
    const first = new Promise((r) => { release = r; });
    mockFetch({ "GET /api/deals": { body: deals },
      "POST /api/deals/1/dismiss": async () => { await first; return { body: { lot_id: 1, deal_id: 1, dismissed: true } }; },
      "POST /api/deals/2/dismiss": { body: { lot_id: 2, deal_id: 2, dismissed: true } } });
    const user = userEvent.setup();
    mount();
    const row1 = (await screen.findByText(/Kaspersky Endpoint Security/)).closest("tr");
    const row2 = screen.getByText(/Dr.Web/).closest("tr");
    await user.click(within(row1).getByRole("button", { name: "Убрать в архив" }));
    await user.click(within(row2).getByRole("button", { name: "Убрать в архив" }));
    await user.click(within(row1).getByRole("button", { name: "Убрать" }));  // stays in flight
    await user.click(within(row2).getByRole("button", { name: "Убрать" }));
    await waitFor(() => expect(screen.queryByText(/Dr.Web/)).toBeNull());
    release();
    await waitFor(() => expect(screen.queryByText(/Kaspersky Endpoint Security/)).toBeNull());
    expect(screen.queryByText(/Dr.Web/)).toBeNull();  // the first callback did not bring it back
  });

  it("sends a 401 to the login page", async () => {
    mockFetch({ "GET /api/deals": { status: 401, body: { detail: "unauthorized" } } });
    const { App } = await import("../app/App.jsx");
    const { render } = await import("@testing-library/react");
    const { MemoryRouter } = await import("react-router");
    render(<MemoryRouter initialEntries={["/deals"]}><App /></MemoryRouter>);
    expect(await screen.findByRole("button", { name: "Войти" })).toBeInTheDocument();
  });
  it("gives the search field an accessible name", async () => {
    mockFetch({ "GET /api/deals": { body: deals } });
    mount();
    expect(await screen.findByRole("searchbox", { name: "Поиск по названию, заказчику" })).toBeInTheDocument();
  });
});
