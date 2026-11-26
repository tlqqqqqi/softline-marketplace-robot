import { describe, it, expect } from "vitest";
import { money, countdown, mskTime, urgency } from "./format.js";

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
