import { describe, it, expect } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import { Settings } from "./Settings.jsx";

const body = { fit_threshold: 4, vendor_discounts: { Kaspersky: "15.00", "Dr.Web": "10.00" },
  weights: { criteria: "0.5", margin: "0.35", urgency: "0.15" } };
const at = (path) => renderAt(path, "/settings/:section?", <Settings />);
const echo = (base) => (c) => ({ body: { ...base, ...c.body } });
const puts = (calls) => calls.filter((c) => c.method === "PUT").map((c) => c.body);

describe("Настройки", () => {
  it("has a section menu and opens «Отбор и оценка» by default", async () => {
    mockFetch({ "GET /api/settings": { body } });
    at("/settings");
    const menu = await screen.findByRole("navigation", { name: "Разделы настроек" });
    for (const name of ["Отбор и оценка", "Скидки вендоров", "Почта", "Telegram", "Уведомления", "Аккаунт"]) {
      expect(within(menu).getByRole("link", { name })).toBeInTheDocument();
    }
    expect(within(menu).getByRole("link", { name: "Почта" })).toHaveAttribute("href", "/settings/mail");
    expect(screen.getByLabelText("Порог соответствия")).toBeInTheDocument();
    expect(screen.queryByLabelText("Получатели отчёта")).toBeNull();
  });

  it("switches the panel from the menu", async () => {
    mockFetch({ "GET /api/settings": { body: { ...body, mail_recipients: [], mail_configured: true } } });
    const user = userEvent.setup();
    at("/settings");
    await user.click(await screen.findByRole("link", { name: "Почта" }));
    expect(await screen.findByLabelText("Получатели отчёта")).toBeInTheDocument();
    expect(screen.queryByLabelText("Порог соответствия")).toBeNull();
  });

  it("saves only the threshold and the weights from «Отбор и оценка»", async () => {
    const { calls } = mockFetch({ "GET /api/settings": { body }, "PUT /api/settings": echo(body) });
    const user = userEvent.setup();
    at("/settings/selection");
    await user.selectOptions(await screen.findByLabelText("Порог соответствия"), "5");
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(puts(calls)).toEqual([{ fit_threshold: 5 }]);
    expect(await screen.findByText("Сохранено")).toBeInTheDocument();
    const m = screen.getByLabelText("Вес маржи");
    await user.clear(m);
    await user.type(m, "0,4");
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(puts(calls)[1]).toEqual({ weights: { criteria: "0.5", margin: "0.4", urgency: "0.15" } });
  });

  describe("Скидки вендоров", () => {
    it("adds a vendor and saves at once, with concrete placeholders", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body }, "PUT /api/settings": echo(body) });
      const user = userEvent.setup();
      at("/settings/vendors");
      const name = await screen.findByLabelText("Новый вендор");
      expect(name).toHaveAttribute("placeholder", "Kaspersky");
      expect(screen.getByLabelText("Скидка нового вендора, %")).toHaveAttribute("placeholder", "12,7");
      await user.type(name, "Astra");
      await user.type(screen.getByLabelText("Скидка нового вендора, %"), "12,5");
      await user.click(screen.getByRole("button", { name: "Добавить" }));
      expect(puts(calls)).toEqual([{ vendor_discounts: { Kaspersky: "15.00", "Dr.Web": "10.00", Astra: "12.5" } }]);
      expect(await screen.findByLabelText("Скидка Astra, %")).toHaveValue("12.5");
    });

    it("adding an existing vendor updates its shown value, so «Сохранить» never writes the old one back", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body }, "PUT /api/settings": echo(body) });
      const user = userEvent.setup();
      at("/settings/vendors");
      await user.type(await screen.findByLabelText("Новый вендор"), "Kaspersky");
      await user.type(screen.getByLabelText("Скидка нового вендора, %"), "20");
      await user.click(screen.getByRole("button", { name: "Добавить" }));
      expect(await screen.findByLabelText("Скидка Kaspersky, %")).toHaveValue("20");
      await user.clear(screen.getByLabelText("Скидка Dr.Web, %"));
      await user.type(screen.getByLabelText("Скидка Dr.Web, %"), "11");
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(puts(calls).at(-1)).toEqual({ vendor_discounts: { Kaspersky: "20", "Dr.Web": "11" } });
    });

    it("removes a vendor and saves at once", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body }, "PUT /api/settings": echo(body) });
      const user = userEvent.setup();
      at("/settings/vendors");
      await user.click(await screen.findByRole("button", { name: "Удалить Dr.Web" }));
      expect(puts(calls)).toEqual([{ vendor_discounts: { Kaspersky: "15.00" } }]);
      expect(screen.queryByLabelText("Скидка Dr.Web, %")).toBeNull();
    });

    it("keeps the row when the server refuses the removal", async () => {
      mockFetch({ "GET /api/settings": { body }, "PUT /api/settings": { status: 500, body: {} } });
      const user = userEvent.setup();
      at("/settings/vendors");
      await user.click(await screen.findByRole("button", { name: "Удалить Dr.Web" }));
      expect(await screen.findByText("Не удалось сохранить")).toBeInTheDocument();
      expect(screen.getByLabelText("Скидка Dr.Web, %")).toBeInTheDocument();
    });

    it("saves an edited discount", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body }, "PUT /api/settings": echo(body) });
      const user = userEvent.setup();
      at("/settings/vendors");
      const k = await screen.findByLabelText("Скидка Kaspersky, %");
      await user.clear(k);
      await user.type(k, "20");
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(puts(calls)).toEqual([{ vendor_discounts: { Kaspersky: "20", "Dr.Web": "10.00" } }]);
    });

    it("refuses a discount outside 0..100 before sending", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body } });
      const user = userEvent.setup();
      at("/settings/vendors");
      const k = await screen.findByLabelText("Скидка Kaspersky, %");
      await user.clear(k);
      await user.type(k, "150");
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(await screen.findByText("Скидка должна быть от 0 до 100%")).toBeInTheDocument();
      expect(puts(calls)).toEqual([]);
    });
  });

  describe("Почта", () => {
    const mailBody = { ...body, mail_recipients: ["boss@example.ru"], mail_from: "robot@example.ru", mail_configured: true };

    it("edits the report recipients, one address per line, and saves them", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: mailBody }, "PUT /api/settings": echo(mailBody) });
      const user = userEvent.setup();
      at("/settings/mail");
      const box = await screen.findByLabelText("Получатели отчёта");
      expect(box).toHaveValue("boss@example.ru");
      expect(screen.getByText("robot@example.ru")).toBeInTheDocument();
      await user.clear(box);
      await user.type(box, "a@example.ru{enter}b@example.ru{enter}a@example.ru");
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(puts(calls)).toEqual([{ mail_recipients: ["a@example.ru", "b@example.ru"] }]);
    });

    it("refuses a malformed address before sending", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: { ...mailBody, mail_recipients: [] } } });
      const user = userEvent.setup();
      at("/settings/mail");
      await user.type(await screen.findByLabelText("Получатели отчёта"), "not-an-address");
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(await screen.findByText("Некорректный адрес: not-an-address")).toBeInTheDocument();
      expect(puts(calls)).toEqual([]);
    });

    it("sends a test e-mail and shows to whom, or the server's short error", async () => {
      let answer = { body: { sent_to: ["boss@example.ru"] } };
      const { calls } = mockFetch({ "GET /api/settings": { body: mailBody }, "POST /api/mail/test": () => answer });
      const user = userEvent.setup();
      at("/settings/mail");
      await user.click(await screen.findByRole("button", { name: "Отправить тестовое письмо" }));
      expect(await screen.findByText("Тестовое письмо отправлено: boss@example.ru")).toBeInTheDocument();
      expect(calls.filter((c) => c.path === "/api/mail/test")).toHaveLength(1);
      answer = { status: 429, body: { detail: "Тестовое письмо можно отправлять не чаще раза в 30 секунд" } };
      await user.click(screen.getByRole("button", { name: "Отправить тестовое письмо" }));
      expect(await screen.findByText("Тестовое письмо можно отправлять не чаще раза в 30 секунд")).toBeInTheDocument();
    });

    it("warns when mail is not configured and blocks the test button", async () => {
      mockFetch({ "GET /api/settings": { body: { ...mailBody, mail_from: "", mail_configured: false } } });
      at("/settings/mail");
      expect(await screen.findByText(/Почта не настроена/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Отправить тестовое письмо" })).toBeDisabled();
    });

    it("asks to save edited recipients before a test e-mail", async () => {
      mockFetch({ "GET /api/settings": { body: mailBody } });
      const user = userEvent.setup();
      at("/settings/mail");
      await user.type(await screen.findByLabelText("Получатели отчёта"), "{enter}b@example.ru");
      expect(screen.getByRole("button", { name: "Отправить тестовое письмо" })).toBeDisabled();
      expect(screen.getByText("Сохраните получателей, чтобы отправить тест")).toBeInTheDocument();
    });
  });

  describe("Уведомления", () => {
    const notify = { min_fit: 4, telegram: true, email: true, quiet_start: null, quiet_end: null, days_off: [], urgent_always: true,
      cohort: { mode: "daily", every_hours: 4, times: ["09:00"] },
      instant: { telegram: true, email: false }, report: { telegram: false, email: true } };
    const INSTANT = "Новая сделка сразу (с КП)";
    const REPORT = "Сводка по расписанию (Excel и КП)";
    const nBody = { ...body, notify, telegram_configured: true };

    it("saves only the edited notification fields", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: nBody }, "PUT /api/settings": echo(nBody) });
      const user = userEvent.setup();
      at("/settings/notify");
      const group = await screen.findByRole("radiogroup", { name: "Порог уведомлений" });
      expect(within(group).getByLabelText("4/5 и выше")).toBeChecked();
      await user.click(within(group).getByLabelText("5/5"));
      await user.click(screen.getByLabelText(`${REPORT}: Почта`));
      await user.type(screen.getByLabelText("Тихие часы с"), "22:00");
      await user.type(screen.getByLabelText("Тихие часы до"), "08:00");
      const days = screen.getByRole("group", { name: "Выходные дни" });
      await user.click(within(days).getByRole("button", { name: "Вс" }));
      await user.click(within(days).getByRole("button", { name: "Сб" }));
      expect(within(days).getByRole("button", { name: "Сб" })).toHaveAttribute("aria-pressed", "true");
      await user.click(screen.getByLabelText("Срочные (КП < 24 ч) присылать всегда"));
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      // only the cell is sent: the master switches are never derived from the matrix
      expect(puts(calls)).toEqual([{ notify: { min_fit: 5, report: { email: false }, quiet_start: "22:00", quiet_end: "08:00", days_off: [5, 6], urgent_always: false } }]);
    });

    it("shows the channel matrix with today's routing and sends only the changed cells (a stale tab never rewrites a cell it did not touch)", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: nBody }, "PUT /api/settings": echo(nBody) });
      const user = userEvent.setup();
      at("/settings/notify");
      expect(await screen.findByLabelText(`${INSTANT}: Telegram`)).toBeChecked();
      expect(screen.getByLabelText(`${INSTANT}: Почта`)).not.toBeChecked();
      expect(screen.getByLabelText(`${REPORT}: Telegram`)).not.toBeChecked();
      expect(screen.getByLabelText(`${REPORT}: Почта`)).toBeChecked();
      await user.click(screen.getByLabelText(`${INSTANT}: Почта`));
      await user.click(screen.getByLabelText(`${REPORT}: Telegram`));
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(puts(calls)).toEqual([{ notify: { instant: { email: true }, report: { telegram: true } } }]);
    });

    it("clearing a channel's boxes sends only the cells, never the master switch", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: nBody }, "PUT /api/settings": echo(nBody) });
      const user = userEvent.setup();
      at("/settings/notify");
      await user.click(await screen.findByLabelText(`${INSTANT}: Telegram`));
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(puts(calls)).toEqual([{ notify: { instant: { telegram: false } } }]);
    });

    it("e-mail master off: ticking one cell sends it on and the channel's other cell explicitly off", async () => {
      const off = { ...notify, email: false, instant: { telegram: true, email: true } };
      const { calls } = mockFetch({ "GET /api/settings": { body: { ...nBody, notify: off } }, "PUT /api/settings": echo(nBody) });
      const user = userEvent.setup();
      at("/settings/notify");
      expect(await screen.findByLabelText(`${REPORT}: Почта`)).not.toBeChecked();
      expect(screen.getByLabelText(`${INSTANT}: Почта`)).not.toBeChecked();
      await user.click(screen.getByLabelText(`${REPORT}: Почта`));
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(puts(calls)).toEqual([{ notify: { report: { email: true }, instant: { email: false } } }]);
    });

    it("Telegram master off with no stored matrix: ticking only reports keeps instant Telegram explicitly off", async () => {
      const old = { ...notify, telegram: false };
      delete old.instant;
      delete old.report;
      const { calls } = mockFetch({ "GET /api/settings": { body: { ...nBody, notify: old } }, "PUT /api/settings": echo(nBody) });
      const user = userEvent.setup();
      at("/settings/notify");
      expect(await screen.findByLabelText(`${INSTANT}: Telegram`)).not.toBeChecked();
      await user.click(screen.getByLabelText(`${REPORT}: Telegram`));
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(puts(calls)).toEqual([{ notify: { report: { telegram: true }, instant: { telegram: false } } }]);
    });

    it("sends nothing when nothing was edited", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: nBody } });
      const user = userEvent.setup();
      at("/settings/notify");
      await user.click(await screen.findByRole("button", { name: "Сохранить" }));
      expect(await screen.findByText("Нет изменений")).toBeInTheDocument();
      expect(puts(calls)).toEqual([]);
    });

    it("sets the digest to every N hours", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: nBody }, "PUT /api/settings": echo(nBody) });
      const user = userEvent.setup();
      at("/settings/notify");
      const group = await screen.findByRole("radiogroup", { name: "Расписание сводки" });
      expect(within(group).getByLabelText("Раз в день в 09:00")).toBeChecked();
      await user.click(within(group).getByLabelText("Каждые N часов"));
      const n = screen.getByLabelText("Интервал, часов");
      await user.clear(n);
      await user.type(n, "6");
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(puts(calls)).toEqual([{ notify: { cohort: { mode: "every", every_hours: 6, times: ["09:00"] } } }]);
    });

    it("refuses an interval outside 1..24", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: nBody } });
      const user = userEvent.setup();
      at("/settings/notify");
      await user.click(within(await screen.findByRole("radiogroup", { name: "Расписание сводки" })).getByLabelText("Каждые N часов"));
      const n = screen.getByLabelText("Интервал, часов");
      await user.clear(n);
      await user.type(n, "30");
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(await screen.findByText("Интервал рассылки: от 1 до 24 часов")).toBeInTheDocument();
      expect(puts(calls)).toEqual([]);
    });

    it("sets the digest to given times, up to six", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: nBody }, "PUT /api/settings": echo(nBody) });
      const user = userEvent.setup();
      at("/settings/notify");
      await user.click(within(await screen.findByRole("radiogroup", { name: "Расписание сводки" })).getByLabelText("В заданное время"));
      const add = screen.getByRole("button", { name: "Добавить время" });
      await user.click(add);
      await user.type(screen.getByLabelText("Время рассылки 2"), "14:30");
      for (let i = 0; i < 4; i++) await user.click(add);
      expect(screen.getAllByLabelText(/Время рассылки \d/)).toHaveLength(6);
      expect(add).toBeDisabled();
      for (let i = 6; i > 2; i--) await user.click(screen.getByRole("button", { name: "Убрать время " + i }));
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(puts(calls)).toEqual([{ notify: { cohort: { mode: "times", every_hours: 4, times: ["09:00", "14:30"] } } }]);
    });

    it("marks Telegram as not configured and disables its toggle", async () => {
      mockFetch({ "GET /api/settings": { body: { ...nBody, telegram_configured: false } } });
      at("/settings/notify");
      expect(await screen.findByText("не настроен")).toBeInTheDocument();
      expect(screen.getByLabelText(`${INSTANT}: Telegram`)).toBeDisabled();
      expect(screen.getByLabelText(`${REPORT}: Telegram`)).toBeDisabled();
      expect(screen.getByLabelText(`${INSTANT}: Почта`)).toBeEnabled();
    });

    it("asks for both ends of the quiet hours before sending", async () => {
      const { calls } = mockFetch({ "GET /api/settings": { body: nBody } });
      const user = userEvent.setup();
      at("/settings/notify");
      await user.type(await screen.findByLabelText("Тихие часы с"), "22:00");
      await user.click(screen.getByRole("button", { name: "Сохранить" }));
      expect(await screen.findByText("Укажите начало и конец тихих часов")).toBeInTheDocument();
      expect(puts(calls)).toEqual([]);
    });
  });

  it("shows the account and logs out", async () => {
    const { calls } = mockFetch({ "GET /api/settings": { body }, "GET /api/me": { body: { login: "manager" } }, "POST /api/logout": { body: { ok: true } } });
    const user = userEvent.setup();
    at("/settings/account");
    expect(await screen.findByText("manager")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Выйти" }));
    expect(calls.some((c) => c.method === "POST" && c.path === "/api/logout")).toBe(true);
    expect(await screen.findByText("login page")).toBeInTheDocument();
  });
});

describe("Чат Telegram", () => {
  const tg = { ...body, telegram_chat_id: "", telegram_configured: true, notify: {} };
  it("saves the chat id and sends a test message", async () => {
    const { calls } = mockFetch({ "GET /api/settings": { body: tg }, "PUT /api/settings": echo(tg),
      "POST /api/telegram/test": { body: { chat_id: "-1001234567890" } },
      "GET /api/telegram/bot": { body: { username: "softline_notify_bot" } } });
    at("/settings/telegram");
    expect(await screen.findByText("@softline_notify_bot")).toBeInTheDocument();
    const input = await screen.findByLabelText("ID чата или канала");
    const user = userEvent.setup();
    await user.type(input, "-1001234567890");
    const form = input.closest("form");
    await user.click(within(form).getByRole("button", { name: "Сохранить" }));
    expect(await within(form).findByText("Сохранено")).toBeInTheDocument();
    expect(puts(calls)).toEqual([{ telegram_chat_id: "-1001234567890" }]);
    await user.click(within(form).getByRole("button", { name: "Отправить тестовое сообщение" }));
    expect(await within(form).findByText("Тестовое сообщение отправлено в чат -1001234567890")).toBeInTheDocument();
  });

  it("rejects a malformed id without saving", async () => {
    const { calls } = mockFetch({ "GET /api/settings": { body: tg }, "PUT /api/settings": echo(tg) });
    at("/settings/telegram");
    const input = await screen.findByLabelText("ID чата или канала");
    const user = userEvent.setup();
    await user.type(input, "abc");
    await user.click(within(input.closest("form")).getByRole("button", { name: "Сохранить" }));
    expect(await screen.findByText(/ID чата: число/)).toBeInTheDocument();
    expect(puts(calls)).toEqual([]);
  });
});
