import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { exportUrl, ExportDialog } from "./ExportDialog.jsx";

describe("exportUrl", () => {
  it("puts the chosen scores and sheets into the query", () => {
    expect(exportUrl([5, 4, 3], ["top", "all"])).toBe("/api/export.xlsx?fit=5%2C4%2C3&sheets=top%2Call");
  });
  it("keeps the fixed sheet order and adds ids when given", () => {
    expect(exportUrl([0], ["platforms", "top"], [7, 9])).toBe("/api/export.xlsx?fit=0&sheets=top%2Cplatforms&ids=7%2C9");
  });
});

describe("ExportDialog", () => {
  it("builds the link from the checkboxes", () => {
    render(<ExportDialog onClose={() => {}} />);
    fireEvent.click(screen.getByLabelText("3/5"));
    fireEvent.click(screen.getByLabelText("Площадки"));
    expect(screen.getByRole("link", { name: "Скачать" }).getAttribute("href"))
      .toBe("/api/export.xlsx?fit=5%2C4&sheets=top%2Call%2Cexcluded");
  });
});
