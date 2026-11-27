import { describe, it, expect } from "vitest";
import { money, countdown, mskTime, urgency, prettyQuote, sameText } from "./format.js";

describe("evidence quotes", () => {
  it("formats raw numbers in a quote", () => {
    expect(prettyQuote("Начальная цена: 389700.0 руб.")).toBe("Начальная цена: 389 700 руб.");
    expect(prettyQuote("Цена 1250.50")).toBe("Цена 1 250,5");
    expect(prettyQuote("ИНН 7701234567")).toBe("ИНН 7701234567");
  });
  it("treats a quote equal to the value after normalisation as the same", () => {
    expect(sameText("Москва.", "  москва ")).toBe(true);
    expect(sameText("389700.0", "389 700 ₽")).toBe(true);
    expect(sameText("Начальная цена: 389700.0 руб.", "389 700 ₽")).toBe(true);
    expect(sameText("Начальная цена: 389700.0 руб.", "389 700 ₽ с НДС")).toBe(false);
    expect(sameText("Оплата в течение 7 рабочих дней", "Оплата в течение 10 рабочих дней")).toBe(false);
    expect(sameText("да", null)).toBe(false);
  });
});

describe("format", () => {
  it("formats money and unknowns", () => {
    expect(money("184500.00")).toBe("184 500 ₽");
    expect(money("10.50")).toBe("10,50 ₽");
    expect(money(null)).toBe("не раскрыто");
  });
  it("counts down to the deadline", () => {
    expect(countdown(175)).toBe("7 д 7 ч");
    expect(countdown(5.5)).toBe("5 ч");
    expect(countdown(-1)).toBe("истёк");
    expect(urgency(10)).toBe("bad");
    expect(urgency(50)).toBe("warn");
  });
  it("shows time in MSK", () => {
    expect(mskTime("2030-03-10T15:00:00Z")).toBe("10.03.2030 18:00");
  });
});
