import { describe, it, expect } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { DealConditions } from "./DealConditions.jsx";

const extra = {
  conditions: [
    { source: "card", label: "Поставка", text: "г Калининград, пл Гуськова, д 1, в течение 5 рабочих дней", quote: null, source_name: null, source_url: null },
    { source: "docs", label: null, text: "Пени 0,1% в день за просрочку", quote: "пени 0,1% от цены Договора", source_name: "Договор.docx", source_url: "https://fixture.example/d" },
  ],
  doc_summaries: [{ name: "Договор.docx", url: "https://fixture.example/d", summary: "Проект договора поставки: пени за просрочку." }],
};

describe("Дополнительные условия", () => {
  it("shows only document conditions not already in «Условия», the quote as a tooltip, no source lines", () => {
    const extra2 = { ...extra, conditions: [...extra.conditions,
      { source: "docs", label: null, text: "Оплата в течение 7 рабочих дней", quote: "оплата 7 р.д.", source_name: "Договор.docx", source_url: null }] };
    render(<DealConditions extra={extra2} shown={["Оплата в течение 7 рабочих дней"]} />);
    const block = screen.getByRole("region", { name: "Дополнительные условия" });
    expect(within(block).queryByText("Поставка")).toBeNull(); // card rows repeat «Условия»
    expect(within(block).queryByText(/Калининград/)).toBeNull();
    expect(within(block).queryByText("Оплата в течение 7 рабочих дней")).toBeNull(); // already shown in «Условия»
    const pen = within(block).getByText("Пени 0,1% в день за просрочку");
    expect(pen).toHaveAttribute("title", "«пени 0,1% от цены Договора» - Договор.docx");
    expect(within(block).queryByText("пени 0,1% от цены Договора")).toBeNull();
    expect(within(block).queryByRole("link")).toBeNull();
    expect(within(block).queryByText(/Документы кратко|Проект договора/)).toBeNull();
  });

  it("shows just the chips line when nothing else remains", () => {
    const flags = [{ key: "delivery_included", label: "Доставка включена", hint: "h", state: "unknown", source: null, quote: null, source_name: null, source_url: null }];
    render(<DealConditions extra={{ flags, conditions: [extra.conditions[0]], doc_summaries: [] }} />);
    const block = screen.getByRole("region", { name: "Дополнительные условия" });
    expect(within(block).getByRole("list", { name: "Ключевые условия" })).toBeInTheDocument();
    expect(within(block).getAllByRole("list")).toHaveLength(1);
    expect(within(block).queryByText(/особых условий не найдено/)).toBeNull();
  });

  it("shows the three chips with да / нет / ? and a tooltip with the evidence", () => {
    const flags = [
      { key: "delivery_included", label: "Доставка включена", hint: "Цена КП должна включать доставку.", state: "yes", source: "docs", quote: "Цена включает стоимость доставки", source_name: "Договор.docx", source_url: null },
      { key: "no_counter_terms", label: "Без встречных условий", hint: "Только условия заказчика.", state: "no", source: "card", quote: "встречные условия поставщика допускаются", source_name: null, source_url: null },
      { key: "extra_requirements", label: "Дополнительные требования", hint: "Требования сверх позиций.", state: "unknown", source: null, quote: null, source_name: null, source_url: null },
    ];
    render(<DealConditions extra={{ flags, conditions: [], doc_summaries: [] }} />);
    const row = screen.getByRole("list", { name: "Ключевые условия" });
    const items = within(row).getAllByRole("listitem");
    expect(items.map((li) => li.textContent)).toEqual(["Доставка включена: да", "Без встречных условий: нет", "Дополнительные требования: ?"]);
    expect(items[0]).toHaveAttribute("title", expect.stringContaining("Цена включает стоимость доставки"));
    expect(items[0]).toHaveAttribute("title", expect.stringContaining("Договор.docx"));
    expect(items[1]).toHaveAttribute("title", expect.stringContaining("карточка лота"));
    expect(items[2]).toHaveAttribute("title", expect.stringContaining("не раскрыто"));
    expect(within(items[2]).getByText("?")).toHaveAttribute("aria-label", "не раскрыто");
  });

  it("renders for an older API answer without the field", () => {
    render(<DealConditions extra={undefined} />);
    expect(screen.getByRole("region", { name: "Дополнительные условия" })).toBeInTheDocument();
  });
});
