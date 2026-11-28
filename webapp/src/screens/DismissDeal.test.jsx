import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockFetch } from "../test/fetchMock.js";
import { DismissDeal } from "./DismissDeal.jsx";

describe("Убрать в архив", () => {
  it("asks for a reason first, then posts it with the note", async () => {
    const onDone = vi.fn();
    const { calls } = mockFetch({ "POST /api/deals/7/dismiss": { body: { lot_id: 3, deal_id: 7, dismissed: true } } });
    const user = userEvent.setup();
    render(<DismissDeal dealId={7} onDone={onDone} />);
    await user.click(screen.getByRole("button", { name: "Убрать в архив" }));
    expect(calls).toEqual([]); // the first click only asks
    const reason = screen.getByRole("combobox", { name: "Причина" });
    expect([...reason.options].map((o) => o.textContent)).toEqual(["Не наш профиль", "Не успеваем", "Невыгодно", "Другое"]);
    await user.selectOptions(reason, "Невыгодно");
    await user.type(screen.getByRole("textbox", { name: "Комментарий" }), "маржа мала");
    await user.click(screen.getByRole("button", { name: "Убрать" }));
    expect(calls.map((c) => [c.method, c.path, c.body])).toEqual([
      ["POST", "/api/deals/7/dismiss", { reason: "unprofitable", note: "маржа мала" }]]);
    expect(onDone).toHaveBeenCalledWith({ lot_id: 3, deal_id: 7, dismissed: true });
  });

  it("can be cancelled and shows an API error", async () => {
    mockFetch({ "POST /api/deals/7/dismiss": { status: 409, body: { detail: "лот сейчас обрабатывается" } } });
    const user = userEvent.setup();
    render(<DismissDeal dealId={7} onDone={() => {}} />);
    await user.click(screen.getByRole("button", { name: "Убрать в архив" }));
    await user.click(screen.getByRole("button", { name: "Отмена" }));
    expect(screen.queryByRole("combobox")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Убрать в архив" }));
    await user.click(screen.getByRole("button", { name: "Убрать" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("лот сейчас обрабатывается");
  });
});
