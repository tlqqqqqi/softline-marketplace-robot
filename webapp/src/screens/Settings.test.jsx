import { describe, it, expect } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import { Settings } from "./Settings.jsx";

const body = { fit_threshold: 4, vendor_discounts: { Kaspersky: "15.00", "Dr.Web": "10.00" } };

describe("Настройки", () => {
  it("edits the threshold and a vendor discount and saves", async () => {
    const { calls } = mockFetch({ "GET /api/settings": { body }, "PUT /api/settings": (c) => ({ body: c.body }) });
    const user = userEvent.setup();
    renderAt("/settings", "/settings", <Settings />);
    const thr = await screen.findByLabelText("Порог соответствия");
    await user.selectOptions(thr, "5");
    const k = screen.getByLabelText("Скидка Kaspersky, %");
    await user.clear(k);
    await user.type(k, "20");
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(calls.find((c) => c.method === "PUT").body).toEqual({ fit_threshold: 5, vendor_discounts: { Kaspersky: "20", "Dr.Web": "10.00" } });
    expect(await screen.findByText("Сохранено")).toBeInTheDocument();
  });

  it("adds a vendor row and removes one", async () => {
    const { calls } = mockFetch({ "GET /api/settings": { body }, "PUT /api/settings": (c) => ({ body: c.body }) });
    const user = userEvent.setup();
    renderAt("/settings", "/settings", <Settings />);
    await user.click(await screen.findByRole("button", { name: "Удалить Dr.Web" }));
    await user.type(screen.getByLabelText("Новый вендор"), "Astra");
    await user.type(screen.getByLabelText("Скидка нового вендора, %"), "12,5");
    await user.click(screen.getByRole("button", { name: "Добавить" }));
    expect(screen.getByLabelText("Скидка Astra, %")).toHaveValue("12.5");
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(calls.find((c) => c.method === "PUT").body).toEqual({ fit_threshold: 4, vendor_discounts: { Kaspersky: "15.00", Astra: "12.5" } });
  });

  it("refuses a discount outside 0..100 before sending", async () => {
    const { calls } = mockFetch({ "GET /api/settings": { body } });
    const user = userEvent.setup();
    renderAt("/settings", "/settings", <Settings />);
    const k = await screen.findByLabelText("Скидка Kaspersky, %");
    await user.clear(k);
    await user.type(k, "150");
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(await screen.findByText("Скидка должна быть от 0 до 100%")).toBeInTheDocument();
    expect(calls.some((c) => c.method === "PUT")).toBe(false);
  });
});
