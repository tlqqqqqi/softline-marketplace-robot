import { describe, it, expect } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockFetch } from "../test/fetchMock.js";
import { renderAt } from "../test/render.jsx";
import detail from "../fixtures/deal_detail.json";
import { Deal } from "./Deal.jsx";

const mountFast = () => renderAt("/deals/1", "/deals/:id", <Deal pollMs={5} />);

const VAT_MISSING = { position: 0, field: "vat_mode", label: "Позиция 1: укажите НДС (22% / без НДС)", editable: true };
const draft = { ...detail.quote, status: "draft", files: [], total_ex_vat: null, vat_total: null, total_with_vat: null,
  refusal: "Позиция 1: укажите НДС (22% / без НДС)" };
const notReady = { ...detail, quote: draft, kp_status: "failed", kp_ready: false, kp_missing: [VAT_MISSING] };

describe("КП: чего не хватает и ход сборки", () => {
  it("fills the missing values right in the checklist and saves them through the price edit", async () => {
    const PRICE_MISSING = { position: 1, field: "offer", label: "Позиция 2: товар каталога не подобран - укажите цену", editable: true };
    const twoLines = { ...draft, lines: [draft.lines[0], { ...draft.lines[0], position: 1, lot_item_id: null, id: 99 }] };
    let saved = false;
    const { calls } = mockFetch({
      "GET /api/deals/1": () => ({ body: saved ? detail : { ...notReady, quote: twoLines, kp_missing: [VAT_MISSING, PRICE_MISSING] } }),
      "PATCH /api/deals/1/prices": () => { saved = true; return { body: detail.quote }; },
    });
    const user = userEvent.setup();
    mountFast();
    const kp = await screen.findByRole("region", { name: "КП" });
    const list = within(kp).getByRole("group", { name: "Чего не хватает для КП" });
    expect(within(kp).getByRole("button", { name: "Пересобрать КП" })).toBeDisabled();
    expect(within(kp).getByRole("alert")).toHaveTextContent("КП не выпущено. Причина: Позиция 1: укажите НДС");
    const save = within(list).getByRole("button", { name: "Сохранить" });
    expect(save).toBeDisabled(); // nothing filled in yet
    await user.selectOptions(within(list).getByRole("combobox", { name: "Позиция 1: укажите НДС (22% / без НДС)" }), "Без НДС");
    await user.type(within(list).getByRole("textbox", { name: "Позиция 2: товар каталога не подобран - укажите цену" }), "1250,5");
    await user.click(save);
    const patch = calls.find((c) => c.method === "PATCH");
    expect(patch.body).toEqual({ lines: [{ position: 0, vat_rate: "exempt" }, { position: 1, unit_price: "1250.5" }], base_revision: draft.revision });
    expect(await within(kp).findByRole("button", { name: "Пересобрать КП" })).toBeEnabled();
    expect(within(kp).queryByRole("group", { name: "Чего не хватает для КП" })).toBeNull();
  });

  it("does not save a price that is not a number", async () => {
    const PRICE_MISSING = { position: 0, field: "unit_price", label: "Позиция 1: укажите цену", editable: true };
    const { calls } = mockFetch({ "GET /api/deals/1": { body: { ...notReady, kp_missing: [PRICE_MISSING] } } });
    const user = userEvent.setup();
    mountFast();
    const list = await screen.findByRole("group", { name: "Чего не хватает для КП" });
    await user.type(within(list).getByRole("textbox", { name: "Позиция 1: укажите цену" }), "abc");
    expect(within(list).getByRole("button", { name: "Сохранить" })).toBeDisabled();
    expect(calls.some((c) => c.method === "PATCH")).toBe(false);
  });

  it("offers to create a draft when no line can be edited yet", async () => {
    const d = { ...detail, quote: null, kp_status: "none", kp_ready: false, kp_missing: [{ ...VAT_MISSING, editable: false }] };
    mockFetch({ "GET /api/deals/1": { body: d } });
    mountFast();
    const kp = await screen.findByRole("region", { name: "КП" });
    expect(within(kp).getByRole("button", { name: "Создать черновик КП" })).toBeEnabled();
    expect(within(kp).queryByRole("link", { name: /Позиция 1/ })).toBeNull();
    expect(within(kp).getByText("Позиция 1: укажите НДС (22% / без НДС)")).toBeInTheDocument();
  });

  it("shows a price-tier note without blocking the КП, and flags the line", async () => {
    const note = { position: 0, field: "price_tier", label: "Позиция 1: тир по количеству вне прайса - проверьте цену", editable: true };
    const items = detail.items.map((it, i) => i === 0 ? { ...it, match: { ...it.match, price_tier_out_of_band: true } } : it);
    const d = { ...detail, items, kp_ready: true, kp_missing: [], kp_notes: [note] };
    mockFetch({ "GET /api/deals/1": { body: d } });
    mountFast();
    const kp = await screen.findByRole("region", { name: "КП" });
    expect(within(kp).getByRole("button", { name: "Пересобрать КП" })).toBeEnabled();
    expect(within(kp).queryByRole("group", { name: "Чего не хватает для КП" })).toBeNull();
    const notes = within(kp).getByRole("note", { name: "Обратите внимание" });
    expect(notes).toHaveTextContent("Позиция 1: тир по количеству вне прайса - проверьте цену");
    expect(screen.getByText("проверьте цену")).toBeInTheDocument();
  });

  it("keeps the button disabled when the deadline has passed", async () => {
    const d = { ...detail, kp_ready: false, kp_missing: [{ position: null, field: "deadline", label: "Срок подачи КП истёк", editable: false }] };
    mockFetch({ "GET /api/deals/1": { body: d } });
    mountFast();
    const kp = await screen.findByRole("region", { name: "КП" });
    expect(within(kp).getByRole("button", { name: "Пересобрать КП" })).toBeDisabled();
    expect(within(kp).getByText("Срок подачи КП истёк")).toBeInTheDocument();
  });

  it("shows the build progress pie while polling, then the download links", async () => {
    const steps = [
      { kp_status: "pending", kp_progress: { state: "queued", pct: 5, step: "в очереди" } },
      { kp_status: "pending", kp_progress: { state: "building", pct: 40, step: "расчёт цены" } },
      { kp_status: "pending", kp_progress: { state: "building", pct: 75, step: "формирование DOCX" } },
      { kp_status: "ready", kp_progress: { state: "ready", pct: 100, step: "готово" } },
    ];
    let gets = 0, posted = false, hold = true;
    const seenPct = new Set();
    mockFetch({
      "GET /api/deals/1": () => {
        gets += 1;
        if (!posted) return { body: { ...detail, quote: null, kp_status: "none", kp_ready: true, kp_missing: [] } };
        const s = steps[Math.min(gets - 2, hold ? 2 : 3)];
        return { body: { ...detail, kp_ready: true, kp_missing: [], ...s, quote: s.kp_status === "ready" ? detail.quote : null } };
      },
      "POST /api/deals/1/kp": () => { posted = true; return { status: 202, body: { deal_id: 1, kp_status: "pending" } }; },
    });
    const user = userEvent.setup();
    mountFast();
    await user.click(await screen.findByRole("button", { name: "Сформировать КП" }));
    expect(screen.getByRole("button", { name: "Сформировать КП" })).toBeDisabled();
    const bar = await screen.findByRole("progressbar", { name: "Формирование КП" });
    expect(await screen.findByText("75% - формирование DOCX")).toBeInTheDocument();
    seenPct.add(bar.getAttribute("aria-valuenow"));
    hold = false;
    expect(await screen.findByRole("link", { name: /DOCX/ })).toHaveAttribute("href", "/api/files/kp/1/1.docx");
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(seenPct.has("75")).toBe(true);
  });
});
