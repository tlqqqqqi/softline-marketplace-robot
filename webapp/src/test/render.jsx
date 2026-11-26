import React from "react";
import { render } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";

export function renderAt(path, pattern, element, extra = null) {
  return render(<MemoryRouter initialEntries={[path]}><Routes>
    <Route path={pattern} element={element} />
    <Route path="/login" element={<div>login page</div>} />
    {extra}
  </Routes></MemoryRouter>);
}
