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

  it("edits the report recipients, one address per line, and saves them", async () => {
    const mailBody = { ...body, mail_recipients: ["boss@example.ru"], mail_from: "robot@example.ru", mail_configured: true };
    const { calls } = mockFetch({ "GET /api/settings": { body: mailBody }, "PUT /api/settings": (c) => ({ body: { ...mailBody, ...c.body } }) });
    const user = userEvent.setup();
    renderAt("/settings", "/settings", <Settings />);
    const box = await screen.findByLabelText("Получатели отчёта");
    expect(box).toHaveValue("boss@example.ru");
    expect(screen.getByText("robot@example.ru")).toBeInTheDocument();
    await user.clear(box);
    await user.type(box, "a@example.ru{enter}b@example.ru{enter}a@example.ru");
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(calls.find((c) => c.method === "PUT").body).toEqual({ fit_threshold: 4, vendor_discounts: body.vendor_discounts, mail_recipients: ["a@example.ru", "b@example.ru"] });
  });

  it("refuses a malformed address before sending", async () => {
    const mailBody = { ...body, mail_recipients: [], mail_from: "robot@example.ru", mail_configured: true };
    const { calls } = mockFetch({ "GET /api/settings": { body: mailBody } });
    const user = userEvent.setup();
    renderAt("/settings", "/settings", <Settings />);
    await user.type(await screen.findByLabelText("Получатели отчёта"), "not-an-address");
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(await screen.findByText("Некорректный адрес: not-an-address")).toBeInTheDocument();
    expect(calls.some((c) => c.method === "PUT")).toBe(false);
  });

  it("sends a test e-mail and shows to whom, or the server's short error", async () => {
    const mailBody = { ...body, mail_recipients: ["a@example.ru"], mail_from: "robot@example.ru", mail_configured: true };
    let answer = { body: { sent_to: ["a@example.ru"] } };
    const { calls } = mockFetch({ "GET /api/settings": { body: mailBody }, "POST /api/mail/test": () => answer });
    const user = userEvent.setup();
    renderAt("/settings", "/settings", <Settings />);
    await user.click(await screen.findByRole("button", { name: "Отправить тестовое письмо" }));
    expect(await screen.findByText("Тестовое письмо отправлено: a@example.ru")).toBeInTheDocument();
    expect(calls.filter((c) => c.method === "POST" && c.path === "/api/mail/test")).toHaveLength(1);
    answer = { status: 429, body: { detail: "Тестовое письмо можно отправлять не чаще раза в 30 секунд" } };
    await user.click(screen.getByRole("button", { name: "Отправить тестовое письмо" }));
    expect(await screen.findByText("Тестовое письмо можно отправлять не чаще раза в 30 секунд")).toBeInTheDocument();
  });

  it("warns when mail is not configured and blocks the test button", async () => {
    mockFetch({ "GET /api/settings": { body: { ...body, mail_recipients: ["a@example.ru"], mail_from: "", mail_configured: false } } });
    renderAt("/settings", "/settings", <Settings />);
    expect(await screen.findByText(/Почта не настроена/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Отправить тестовое письмо" })).toBeDisabled();
  });

  it("asks to save edited recipients before a test e-mail", async () => {
    mockFetch({ "GET /api/settings": { body: { ...body, mail_recipients: ["a@example.ru"], mail_from: "r@example.ru", mail_configured: true } } });
    const user = userEvent.setup();
    renderAt("/settings", "/settings", <Settings />);
    await user.type(await screen.findByLabelText("Получатели отчёта"), "{enter}b@example.ru");
    expect(screen.getByRole("button", { name: "Отправить тестовое письмо" })).toBeDisabled();
    expect(screen.getByText("Сохраните получателей, чтобы отправить тест")).toBeInTheDocument();
  });
});
