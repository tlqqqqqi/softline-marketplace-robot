import { describe, it, expect } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import { Route } from "react-router";
import { Login } from "./Login.jsx";

describe("Вход", () => {
  it("signs in and goes to the deals", async () => {
    const { calls } = mockFetch({ "POST /api/login": { body: { ok: true } } });
    const user = userEvent.setup();
    renderAt("/login-form", "/login-form", <Login />, <Route path="/deals" element={<div>deals page</div>} />);
    await user.type(screen.getByLabelText("Логин"), "jury");
    await user.type(screen.getByLabelText("Пароль"), "secret");
    await user.click(screen.getByRole("button", { name: "Войти" }));
    expect(calls[0].body).toEqual({ login: "jury", password: "secret" });
    expect(await screen.findByText("deals page")).toBeInTheDocument();
  });
  it("says when the password is wrong", async () => {
    mockFetch({ "POST /api/login": { status: 401, body: { detail: "bad_credentials" } } });
    const user = userEvent.setup();
    renderAt("/login-form", "/login-form", <Login />);
    await user.type(screen.getByLabelText("Логин"), "jury");
    await user.type(screen.getByLabelText("Пароль"), "x");
    await user.click(screen.getByRole("button", { name: "Войти" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Неверный логин или пароль");
  });
});
