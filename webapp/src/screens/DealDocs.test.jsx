import { describe, it, expect, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockFetch } from "../test/fetchMock.js";
import { DealDocs } from "./DealDocs.jsx";

const links = [{ name: "ТЗ.docx", url: "https://fixture.example/tz.docx" }, { name: "Старый.doc", url: "https://fixture.example/old.doc" }];
const done = {
  state: "ok", note: null, requested_at: null, started_at: null, finished_at: "2030-03-10T12:00:00Z",
  docs: [
    { name: "ТЗ.docx", url: "https://fixture.example/tz.docx", kind: "docx", ok: true, error: null, pages: null, truncated: false },
    { name: "Старый.doc", url: "https://fixture.example/old.doc", kind: "doc", ok: false, error: "формат не поддерживается", pages: null, truncated: false },
  ],
  facts: [
    { key: "payment", label: "Оплата", value: "постоплата 5 дн.", from_docs: true, quote: "в течение 5 рабочих дней", source_name: "ТЗ.docx", source_url: "https://fixture.example/tz.docx" },
    { key: "tz_complexity", label: "Сложность ТЗ", value: "простое", from_docs: true, quote: null, source_name: null, source_url: null },
  ],
  risks: ["штраф 10%"],
};

describe("Документы сделки", () => {
  it("queues a read, polls while it runs, then shows per-document results and facts with quotes", async () => {
    let release;
    const gate = new Promise((r) => { release = r; });
    const { calls } = mockFetch({
      "POST /api/deals/7/read-docs": { status: 202, body: { state: "queued", docs: [], facts: [], risks: [] } },
      "GET /api/deals/7/read-docs": async () => { await gate; return { body: done }; },
    });
    const onDone = vi.fn();
    render(<DealDocs dealId={7} initial={{ state: "never", note: "документы ещё не читались", docs: [], facts: [], risks: [] }}
      links={links} onDone={onDone} pollMs={5} />);
    const block = screen.getByRole("region", { name: "Документы" });
    expect(within(block).getByText("не читались")).toBeInTheDocument();
    expect(within(block).getByRole("link", { name: "ТЗ.docx" })).toBeInTheDocument();
    await userEvent.click(within(block).getByRole("button", { name: "Прочитать документы" }));
    expect(await within(block).findByRole("button", { name: "Читаем..." })).toBeDisabled();
    expect(within(block).getByText("в очереди")).toBeInTheDocument();
    release();
    expect(await within(block).findByText("прочитаны")).toBeInTheDocument();
    expect(within(block).getByText("формат не поддерживается")).toBeInTheDocument();
    expect(within(block).getByText("постоплата 5 дн.")).toBeInTheDocument();
    expect(within(block).getByText("в течение 5 рабочих дней")).toBeInTheDocument();
    expect(within(block).getByText(/штраф 10%/)).toBeInTheDocument();
    expect(onDone).toHaveBeenCalledTimes(1);
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
    expect(within(block).getByRole("button", { name: "Прочитать заново" })).toBeEnabled();
  });

  it("shows the refusal when the lot is busy", async () => {
    mockFetch({ "POST /api/deals/7/read-docs": { status: 409, body: { detail: "лот сейчас обрабатывается, повторите через минуту" } } });
    render(<DealDocs dealId={7} initial={{ state: "never", docs: [], facts: [], risks: [] }} links={links} pollMs={5} />);
    await userEvent.click(screen.getByRole("button", { name: "Прочитать документы" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("лот сейчас обрабатывается");
  });

  it("has no read button without documents", () => {
    render(<DealDocs dealId={7} initial={{ state: "no_docs", docs: [], facts: [], risks: [] }} links={[]} />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText("Документов нет")).toBeInTheDocument();
  });

  it("keeps polling a read that was already queued when the page opened", async () => {
    mockFetch({ "GET /api/deals/7/read-docs": { body: done } });
    render(<DealDocs dealId={7} initial={{ state: "queued", docs: [], facts: [], risks: [] }} links={links} pollMs={5} />);
    await waitFor(() => expect(screen.getByText("прочитаны")).toBeInTheDocument());
  });
});
