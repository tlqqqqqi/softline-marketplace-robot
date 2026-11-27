import { describe, it, expect } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import { Start } from "./Start.jsx";

const mount = () => renderAt("/", "/", <Start />);

describe("Стартовая страница", () => {
  it("names the product, says what it does and offers the two paths", async () => {
    mockFetch({ "GET /api/me": { status: 401, body: { detail: "нужен вход" } } });
    mount();
    expect(screen.getByRole("heading", { level: 1, name: /Робот маркетплейсов ПО/ })).toBeInTheDocument();
    expect(screen.getByText(/коммерческое предложение/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Идеальные заявки/ })).toHaveAttribute("href", "/ideal");
    await waitFor(() => expect(screen.getByRole("link", { name: /Рабочий продукт/ })).toHaveAttribute("href", "/login"));
  });

  it("sends a signed-in manager straight into the product", async () => {
    mockFetch({ "GET /api/me": { body: { login: "jury" } } });
    mount();
    await waitFor(() => expect(screen.getByRole("link", { name: /Рабочий продукт/ })).toHaveAttribute("href", "/deals"));
  });
});
