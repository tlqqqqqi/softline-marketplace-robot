import { describe, it, expect } from "vitest";
import { safeHref } from "./links.js";

describe("safeHref", () => {
  it("keeps http and https links", () => {
    expect(safeHref("https://zakupki.gov.ru/epz/1")).toBe("https://zakupki.gov.ru/epz/1");
    expect(safeHref("  http://store.example/kes ")).toBe("http://store.example/kes");
    expect(safeHref("HTTPS://X.example/")).toBe("HTTPS://X.example/");
  });
  it("drops every other scheme and garbage", () => {
    for (const bad of ["javascript:alert(1)", " JaVaScRiPt:alert(1)", "data:text/html,<b>", "file:///etc/passwd",
      "vbscript:x", "//evil.example/x", "/api/files/1", "not a url", "", null, undefined, 42]) {
      expect(safeHref(bad)).toBeNull();
    }
  });
});
