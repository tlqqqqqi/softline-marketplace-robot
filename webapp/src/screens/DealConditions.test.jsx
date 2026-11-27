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
  it("shows card conditions, quoted document conditions and a summary per document", () => {
    render(<DealConditions extra={extra} />);
    const block = screen.getByRole("region", { name: "Дополнительные условия" });
    expect(within(block).getByText("Поставка")).toBeInTheDocument();
    expect(within(block).getByText("г Калининград, пл Гуськова, д 1, в течение 5 рабочих дней")).toBeInTheDocument();
    expect(within(block).getByText("Пени 0,1% в день за просрочку")).toBeInTheDocument();
    expect(within(block).getByText("пени 0,1% от цены Договора")).toBeInTheDocument();
    const summaries = within(block).getByRole("list", { name: "Документы кратко" });
    expect(within(summaries).getByRole("link", { name: "Договор.docx" })).toHaveAttribute("href", "https://fixture.example/d");
    expect(within(summaries).getByText(/Проект договора поставки/)).toBeInTheDocument();
  });

  it("says so when nothing is known yet", () => {
    render(<DealConditions extra={{ conditions: [], doc_summaries: [] }} />);
    const block = screen.getByRole("region", { name: "Дополнительные условия" });
    expect(within(block).getByText(/особых условий не найдено/)).toBeInTheDocument();
  });

  it("renders for an older API answer without the field", () => {
    render(<DealConditions extra={undefined} />);
    expect(screen.getByRole("region", { name: "Дополнительные условия" })).toBeInTheDocument();
  });
});
