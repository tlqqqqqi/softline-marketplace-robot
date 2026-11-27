import { describe, it, expect } from "vitest";
import { screen, within } from "@testing-library/react";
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
    await user.click(screen.getByRole("button", { name: "5/5" }));
    expect(calls.at(-1).search).toBe("?min_fit=5");
    await user.click(screen.getByRole("button", { name: "все" }));
    expect(calls.at(-1).search).toBe("?min_fit=0");
    await user.type(screen.getByRole("searchbox"), "ред ос");
    expect(screen.queryByText(/Kaspersky/)).not.toBeInTheDocument();
    expect(screen.getByText(/Dr.Web/)).toBeInTheDocument();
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

  it("sends a 401 to the login page", async () => {
    mockFetch({ "GET /api/deals": { status: 401, body: { detail: "unauthorized" } } });
    const { App } = await import("../app/App.jsx");
    const { render } = await import("@testing-library/react");
    const { MemoryRouter } = await import("react-router");
    render(<MemoryRouter initialEntries={["/deals"]}><App /></MemoryRouter>);
    expect(await screen.findByRole("button", { name: "Войти" })).toBeInTheDocument();
  });
});
