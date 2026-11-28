import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { mockFetch } from "../test/fetchMock.js";
import { App } from "./App.jsx";
import { afterLogin } from "./RequireLogin.jsx";

const at = (path) => render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
const EMPTY = { items: [], total: 0, min_fit: 0 };
const DENIED = { status: 401, body: { detail: "нужен вход" } };

// There is no anonymous access: the start page and the showcase need the login, then the visitor lands where they wanted.
function signedOutUntilLogin() {
  let signedIn = false;
  return mockFetch({
    "GET /api/me": () => (signedIn ? { body: { login: "jury" } } : DENIED),
    "POST /api/login": () => { signedIn = true; return { body: { ok: true } }; },
    "GET /api/public/deals": () => (signedIn ? { body: EMPTY } : DENIED),
  });
}

async function logIn(user) {
  await user.type(await screen.findByLabelText("Логин"), "jury");
  await user.type(screen.getByLabelText("Пароль"), "s3cret");
  await user.click(screen.getByRole("button", { name: "Войти" }));
}

describe("Вход обязателен", () => {
  it("an anonymous visitor of /ideal goes to the login and, after it, back to the showcase", async () => {
    const { calls } = signedOutUntilLogin();
    const user = userEvent.setup();
    at("/ideal");
    expect(await screen.findByRole("heading", { name: "Вход" })).toBeInTheDocument();
    expect(calls.some((c) => c.path === "/api/public/deals")).toBe(false);
    await logIn(user);
    expect(await screen.findByText(/пока нет/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Идеальные заявки" })).toBeInTheDocument();
  });

  it("an anonymous visitor of / goes to the login and, after it, to the start page", async () => {
    signedOutUntilLogin();
    const user = userEvent.setup();
    at("/");
    expect(await screen.findByRole("heading", { name: "Вход" })).toBeInTheDocument();
    await logIn(user);
    expect(await screen.findByRole("heading", { level: 1, name: /Робот маркетплейсов ПО/ })).toBeInTheDocument();
  });

  it("a server error on the session check shows a retry instead of the login", async () => {
    let up = false;
    mockFetch({
      "GET /api/me": () => (up ? { body: { login: "jury" } } : { status: 502, body: { detail: "bad gateway" } }),
      "GET /api/public/deals": { body: EMPTY },
    });
    const user = userEvent.setup();
    at("/ideal");
    expect(await screen.findByText("Не удалось связаться с сервером")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Вход" })).not.toBeInTheDocument();
    up = true;
    await user.click(screen.getByRole("button", { name: "Повторить" }));
    expect(await screen.findByText(/пока нет/)).toBeInTheDocument();
  });

  it("a network failure on the session check shows a retry, not the login", async () => {
    globalThis.fetch = async () => { throw new TypeError("Failed to fetch"); };
    at("/ideal");
    expect(await screen.findByText("Не удалось связаться с сервером")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Вход" })).not.toBeInTheDocument();
  });

  it("a signed-in visitor sees the showcase straight away", async () => {
    mockFetch({ "GET /api/me": { body: { login: "jury" } }, "GET /api/public/deals": { body: EMPTY } });
    at("/ideal");
    expect(await screen.findByText(/пока нет/)).toBeInTheDocument();
  });
});

describe("afterLogin", () => {
  it("returns to an in-app path only, else to the deal list", () => {
    expect(afterLogin({ from: "/ideal/5" })).toBe("/ideal/5");
    expect(afterLogin({ from: "/" })).toBe("/");
    for (const state of [null, {}, { from: "//evil.example" }, { from: "https://evil.example" }, { from: "/login" }, { from: 5 }])
      expect(afterLogin(state)).toBe("/deals");
  });
});
