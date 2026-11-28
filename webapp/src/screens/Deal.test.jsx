import { describe, it, expect } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import detail from "../fixtures/deal_detail.json";
import { Deal } from "./Deal.jsx";

const mount = () => renderAt("/deals/1", "/deals/:id", <Deal />);
const mountFast = () => renderAt("/deals/1", "/deals/:id", <Deal pollMs={5} />);

describe("Сделка", () => {
  it("shows facts without source lines, «не раскрыто» for nulls and one platform link in the header", async () => {
    mockFetch({ "GET /api/deals/1": { body: detail } });
    mount();
    expect(await screen.findByRole("heading", { name: /Kaspersky Endpoint Security/ })).toBeInTheDocument();
    const facts = screen.getByRole("region", { name: "Условия" });
    expect(within(facts).getByText("Требования")).toBeInTheDocument();
    expect(within(facts).getAllByText("не раскрыто").length).toBeGreaterThan(0);
    expect(within(facts).getAllByText(/Оплата в течение 7 рабочих дней/)).toHaveLength(1);
    expect(within(facts).queryByText(/карточка в списке|карточка лота/)).toBeNull();
    expect(within(facts).queryByRole("link")).toBeNull();
    expect(facts.querySelector("blockquote")).toBeNull();
    expect(screen.getByRole("link", { name: /Открыть на площадке/ })).toHaveAttribute("href", "https://fixture.example/lots/FX-1001");
  });

  it("puts a quote that adds to the value into the value's tooltip, numbers formatted", async () => {
    const ev = { ...detail.evidence.nmc, quote: "Начальная цена: 389700.0 руб., с НДС 22%" };
    mockFetch({ "GET /api/deals/1": { body: { ...detail, evidence: { ...detail.evidence, nmc: ev } } } });
    mount();
    const facts = await screen.findByRole("region", { name: "Условия" });
    expect(within(facts).queryByText(/Начальная цена/)).toBeNull();
    const nmc = within(facts).getByText("НМЦ").nextElementSibling;
    expect(nmc).toHaveAttribute("title", "Начальная цена: 389 700 руб., с НДС 22%");
    // a quote restating the value adds nothing: no tooltip
    const pay = within(facts).getByText("Оплата").nextElementSibling;
    expect(pay).not.toHaveAttribute("title");
  });

  it("marks a retro deal on its page", async () => {
    mockFetch({ "GET /api/deals/1": { body: { ...detail, retro: true } } });
    mount();
    expect(await screen.findByText(/ретро: прошедшая закупка/)).toBeInTheDocument();
  });

  it("shows no retro badge on a live deal", async () => {
    mockFetch({ "GET /api/deals/1": { body: detail } });
    mount();
    await screen.findByRole("heading", { name: /Kaspersky Endpoint Security/ });
    expect(screen.queryByText(/ретро/)).toBeNull();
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

  it("renders an unsafe source link as plain text", async () => {
    const d = structuredClone(detail);
    d.url = "javascript:alert(1)";
    d.docs = [{ name: "ТЗ.docx", url: "javascript:alert(2)" }];
    mockFetch({ "GET /api/deals/1": { body: d } });
    mount();
    await screen.findByRole("heading", { name: /Kaspersky Endpoint Security/ });
    expect(screen.queryByRole("link", { name: /Открыть на площадке/ })).toBeNull();
    expect(screen.getByText("Открыть на площадке")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "ТЗ.docx" })).toBeNull();
  });

  it("edits a unit price into a new revision and waits for the rebuilt files", async () => {
    const rev2 = { ...detail.quote, id: 2, revision: 2, source: "manager", total_ex_vat: "150000.00", total_with_vat: "150000.00", files: [] };
    const rebuilt = { ...rev2, files: [{ kind: "docx", url: "/api/files/kp/1/2.docx", size_bytes: 20000 }, { kind: "pdf", url: "/api/files/kp/1/2.pdf", size_bytes: 40000 }] };
    let patched = false;
    const { calls } = mockFetch({
      "GET /api/deals/1": () => ({ body: patched ? { ...detail, quote: rebuilt, kp_status: "ready" } : detail }),
      "PATCH /api/deals/1/prices": () => { patched = true; return { body: rev2 }; },
    });
    const user = userEvent.setup();
    mountFast();
    const kp = await screen.findByRole("region", { name: "КП" });
    expect(within(kp).getByText(/Ревизия 1/)).toBeInTheDocument();
    expect(within(kp).getByRole("link", { name: /DOCX/ })).toHaveAttribute("href", "/api/files/kp/1/1.docx");
    const save = screen.getByRole("button", { name: "Сохранить цены" });
    expect(save).toBeDisabled();
    const input = screen.getByLabelText("Цена за единицу, позиция 1");
    await user.clear(input);
    await user.type(input, "3000");
    expect(save).toBeEnabled();
    await user.click(save);
    expect(calls.find((c) => c.method === "PATCH").body).toEqual({ lines: [{ position: 0, unit_price: "3000" }], base_revision: 1 });
    expect(await within(kp).findByText(/Ревизия 2/)).toBeInTheDocument();
    expect(await within(kp).findByRole("link", { name: /PDF/ })).toHaveAttribute("href", "/api/files/kp/1/2.pdf");
    expect(within(kp).getAllByText("150 000 ₽").length).toBe(2);
  });

  it("reports a 409 conflict on a price edit with a reload hint and keeps the typed prices", async () => {
    mockFetch({
      "GET /api/deals/1": { body: detail },
      "PATCH /api/deals/1/prices": { status: 409, body: { detail: "КП уже изменено: последняя ревизия 2, правка сделана по ревизии 1" } },
    });
    const user = userEvent.setup();
    mount();
    const input = await screen.findByLabelText("Цена за единицу, позиция 1");
    await user.clear(input);
    await user.type(input, "3000");
    await user.click(screen.getByRole("button", { name: "Сохранить цены" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/последняя ревизия 2/);
    expect(alert).toHaveTextContent(/Обновите страницу/);
    expect(screen.getByLabelText("Цена за единицу, позиция 1")).toHaveValue("3000");
  });

  it("sends the revision the edit started on even when a rebuild loads a newer one meanwhile", async () => {
    const rev2 = { ...detail.quote, id: 2, revision: 2 };
    let flip = false;
    const { calls } = mockFetch({
      "GET /api/deals/1": () => ({ body: flip ? { ...detail, quote: rev2, kp_status: "ready" } : { ...detail, kp_status: "pending" } }),
      "PATCH /api/deals/1/prices": { status: 409, body: { detail: "КП уже изменено" } },
    });
    const user = userEvent.setup();
    mountFast();
    const input = await screen.findByLabelText("Цена за единицу, позиция 1");
    await user.clear(input);
    await user.type(input, "3000");
    flip = true;
    expect(await screen.findByText(/Ревизия 2/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Сохранить цены" }));
    await screen.findByRole("alert");
    expect(calls.find((c) => c.method === "PATCH").body.base_revision).toBe(1);
  });

  it("sets quantity, VAT and price on a line derived from the lot title", async () => {
    const titleLine = { ...detail.quote.lines[0], lot_item_id: null, position: 0, name: "ГРАНД-Смета", sku: "ON-REQUEST-pk-grand-smeta",
      qty: "0.000", vat: null, vat_mode: "unknown", catalog_price: null, override_price: null, unit_price: "0.00" };
    const d = { ...detail, items: [], quote: { ...detail.quote, lines: [titleLine], total_ex_vat: null, vat_total: null, total_with_vat: null, files: [] } };
    const { calls } = mockFetch({
      "GET /api/deals/1": { body: d },
      "PATCH /api/deals/1/prices": { body: { ...d.quote, revision: 2, source: "manager" } },
    });
    const user = userEvent.setup();
    mount();
    const qtyInput = await screen.findByLabelText("Количество, позиция 1");
    expect(screen.getByText("ГРАНД-Смета")).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Сохранить цены" });
    await user.type(qtyInput, "0");
    expect(save).toBeDisabled(); // qty must be > 0
    await user.clear(qtyInput);
    await user.type(qtyInput, "3");
    await user.selectOptions(screen.getByLabelText("НДС, позиция 1"), "0.22");
    const price = screen.getByLabelText("Цена за единицу, позиция 1");
    await user.clear(price);
    await user.type(price, "1000");
    await user.click(save);
    expect(calls.find((c) => c.method === "PATCH").body).toEqual({
      lines: [{ position: 0, unit_price: "1000", qty: "3", vat_rate: "0.22" }], base_revision: 1 });
    expect(await screen.findByText(/Ревизия 2/)).toBeInTheDocument();
  });

  it("sends an explicit zero price on a line that has no price yet", async () => {
    const titleLine = { ...detail.quote.lines[0], lot_item_id: null, qty: "1.000", vat: "0", vat_mode: "exempt",
      override_price: null, unit_price: "0.00", line_ex_vat: "0.00", line_vat: "0.00", line_total: "0.00" };
    const d = { ...detail, items: [], quote: { ...detail.quote, lines: [titleLine] } };
    const { calls } = mockFetch({ "GET /api/deals/1": { body: d }, "PATCH /api/deals/1/prices": { body: d.quote } });
    const user = userEvent.setup();
    mount();
    const price = await screen.findByLabelText("Цена за единицу, позиция 1");
    await user.clear(price);
    await user.type(price, "0");
    await user.click(screen.getByRole("button", { name: "Сохранить цены" }));
    expect(calls.find((c) => c.method === "PATCH").body.lines).toEqual([{ position: 0, unit_price: "0" }]);
  });

  it("does not send a price edit that changes nothing", async () => {
    const { calls } = mockFetch({ "GET /api/deals/1": { body: detail } });
    const user = userEvent.setup();
    mount();
    const input = await screen.findByLabelText("Цена за единицу, позиция 1");
    await user.clear(input);
    await user.type(input, "3150");
    const save = screen.getByRole("button", { name: "Сохранить цены" });
    expect(save).toBeDisabled();
    await user.click(save);
    expect(calls.some((c) => c.method === "PATCH")).toBe(false);
  });

  it("queues a КП build, shows it is being built and polls until ready", async () => {
    let gets = 0, done = false;
    const { calls } = mockFetch({
      "GET /api/deals/1": () => {
        gets += 1;
        if (gets === 1) return { body: { ...detail, quote: null, kp_status: "none" } };
        return { body: done ? detail : { ...detail, quote: null, kp_status: "pending" } };
      },
      "POST /api/deals/1/kp": { status: 202, body: { deal_id: 1, kp_status: "pending" } },
    });
    const user = userEvent.setup();
    mountFast();
    await user.click(await screen.findByRole("button", { name: "Сформировать КП" }));
    expect(calls.some((c) => c.method === "POST" && c.path === "/api/deals/1/kp")).toBe(true);
    expect(await screen.findByText("КП формируется")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Сформировать КП" })).toBeDisabled();
    await waitFor(() => expect(gets).toBeGreaterThanOrEqual(3));
    done = true;
    expect(await screen.findByText(/Ревизия 1/)).toBeInTheDocument();
    expect(screen.queryByText("КП формируется")).toBeNull();
  });

  it("keeps the current quote while a rebuild is pending and reports a failed build", async () => {
    let gets = 0;
    mockFetch({
      "GET /api/deals/1": () => ({ body: (gets += 1) === 1 ? detail : { ...detail, kp_status: "failed" } }),
      "POST /api/deals/1/kp": { status: 202, body: { deal_id: 1, kp_status: "pending" } },
    });
    const user = userEvent.setup();
    mountFast();
    await user.click(await screen.findByRole("button", { name: "Пересобрать КП" }));
    expect(await screen.findByText(/Ревизия 1/)).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось сформировать КП");
  });

  it("titles criteria with the deal's own score and hides on-request placeholder articles", async () => {
    const d = structuredClone(detail);
    d.met = 1;
    d.items[0].match.sku = "ON-REQUEST-pk-grand-smeta";
    d.margin_detail = { ...d.margin_detail, margin: null, margin_pct: null };
    mockFetch({ "GET /api/deals/1": { body: d } });
    mount();
    expect(await screen.findByRole("region", { name: "Критерии 1/5" })).toBeInTheDocument();
    expect(screen.queryByText(/ON-REQUEST-/)).not.toBeInTheDocument();
    expect(screen.queryByText(/не раскрыто \(не раскрыто\)/)).not.toBeInTheDocument();
  });

  it("archives a live deal by hand and offers to bring it back", async () => {
    let archived = false;
    const { calls } = mockFetch({
      "GET /api/deals/1": () => ({ body: archived ? { ...detail, stage: "excluded", reason: "исключено: Убрано вручную: Не успеваем" } : detail }),
      "POST /api/deals/1/dismiss": () => { archived = true; return { body: { lot_id: detail.lot_id, deal_id: 1, dismissed: true } }; },
      ["POST /api/lots/" + detail.lot_id + "/restore"]: () => { archived = false; return { body: { lot_id: detail.lot_id, stage: "matched", deal_id: 1, restored: true } }; },
    });
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "Убрать в архив" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Причина" }), "Не успеваем");
    await user.click(screen.getByRole("button", { name: "Убрать" }));
    expect(await screen.findByText(/Сделка в архиве/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Вернуть в сделки" }));
    expect(await screen.findByRole("button", { name: "Убрать в архив" })).toBeInTheDocument();
    expect(calls.filter((c) => c.method === "POST").map((c) => c.path)).toEqual(["/api/deals/1/dismiss", "/api/lots/" + detail.lot_id + "/restore"]);
  });

  it("puts Критерии under Маржа in the right column, without source lines", async () => {
    mockFetch({ "GET /api/deals/1": { body: detail } });
    mount();
    const crit = await screen.findByRole("region", { name: "Критерии 5/5" });
    const margin = screen.getByRole("region", { name: "Маржа" });
    expect(margin.parentElement).toBe(crit.parentElement);
    expect(margin.compareDocumentPosition(crit) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(crit.querySelector("blockquote")).toBeNull();
    expect(within(crit).queryByRole("link")).toBeNull();
  });

  it("collapses the hard filters into one line with a «Подробнее» toggle", async () => {
    mockFetch({ "GET /api/deals/1": { body: detail } });
    const user = userEvent.setup();
    mount();
    const hard = await screen.findByRole("region", { name: "Жёсткие фильтры" });
    expect(hard).toHaveTextContent("Фильтры: 5 из 5 пройдены");
    expect(within(hard).queryByText("H1")).toBeNull();
    const more = within(hard).getByRole("button", { name: "Подробнее" });
    expect(more).toHaveAttribute("aria-expanded", "false");
    await user.click(more);
    expect(within(hard).getByText("H1")).toBeInTheDocument();
    expect(within(hard).getByRole("button", { name: "Свернуть" })).toHaveAttribute("aria-expanded", "true");
  });

  it("names the failed hard filter in the summary line", async () => {
    const d = { ...detail, hard_checks: detail.hard_checks.map((c) => c.code === "H4" ? { ...c, state: "fail" } : c.code === "H5" ? { ...c, state: "unknown" } : c) };
    mockFetch({ "GET /api/deals/1": { body: d } });
    mount();
    const hard = await screen.findByRole("region", { name: "Жёсткие фильтры" });
    expect(hard).toHaveTextContent("Фильтры: 3 из 5 пройдены; не пройден: H4 Не только для МСП; не раскрыто: H5");
  });

  it("has a back arrow to the list, a platform button and no reason line under the header", async () => {
    mockFetch({ "GET /api/deals/1": { body: { ...detail, reason: "4/5: нет в каталоге: 1 поз." } } });
    mount();
    const back = await screen.findByRole("link", { name: "Назад: Сделки" });
    expect(back).toHaveTextContent("← Сделки");
    expect(back).toHaveAttribute("href", "/deals");
    const ext = screen.getByRole("link", { name: /Открыть на площадке/ });
    expect(ext).toHaveClass("btn");
    expect(ext.querySelector("svg")).not.toBeNull();
    expect(screen.queryByText("4/5: нет в каталоге: 1 поз.")).toBeNull();
  });

  it("the back arrow keeps the list filters it came from", async () => {
    mockFetch({ "GET /api/deals/1": { body: detail } });
    const { render } = await import("@testing-library/react");
    const { MemoryRouter, Route, Routes } = await import("react-router");
    render(<MemoryRouter initialEntries={[{ pathname: "/deals/1", state: { from: "?fit=5,4" } }]}>
      <Routes><Route path="/deals/:id" element={<Deal />} /></Routes></MemoryRouter>);
    expect(await screen.findByRole("link", { name: "Назад: Сделки" })).toHaveAttribute("href", "/deals?fit=5,4");
  });

  it("puts «Сохранить цены» under the positions table", async () => {
    mockFetch({ "GET /api/deals/1": { body: detail } });
    mount();
    const items = await screen.findByRole("region", { name: "Позиции" });
    const table = within(items).getByRole("table");
    const save = within(items).getByRole("button", { name: "Сохранить цены" });
    expect(table.compareDocumentPosition(save) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
