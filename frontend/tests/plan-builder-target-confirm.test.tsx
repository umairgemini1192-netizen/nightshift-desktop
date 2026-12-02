import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import PlanBuilderPage from "../src/modules/plan-builder/Page";

describe("Plan Builder target project confirmation", () => {
  it("asks before adding a phase and selects the placeholder title", async () => {
    const user = userEvent.setup();
    render(<MemoryRouter><PlanBuilderPage /></MemoryRouter>);
    await screen.findByText(/Foundation & Schema Migrations/i);
    const before = screen.queryAllByRole("checkbox", { name: /^Select / }).length;

    await user.click(screen.getByRole("button", { name: "Add phase" }));
    const dialog = screen.getByRole("alertdialog");
    expect(within(dialog).getByText(/Target project:/)).toBeInTheDocument();
    // Nothing is added until the owner confirms.
    expect(screen.queryAllByRole("checkbox", { name: /^Select / }).length).toBe(before);

    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryAllByRole("checkbox", { name: /^Select / }).length).toBe(before);

    await user.click(screen.getByRole("button", { name: "Add phase" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Add phase" }));
    const title = (await screen.findByLabelText("Title")) as HTMLInputElement;
    await waitFor(() => expect(title.selectionStart).toBe(0));
    expect(title.selectionEnd).toBe(title.value.length);
    expect(title.value).toMatch(/^Phase \d+: New Feature$/);
  });

  it("asks before starting a run and only starts after confirmation", async () => {
    const user = userEvent.setup();
    const bridge = useAppStore.getState().bridge;
    const call = vi.spyOn(bridge, "call");
    render(<MemoryRouter><PlanBuilderPage /></MemoryRouter>);
    await screen.findByText(/Foundation & Schema Migrations/i);

    await user.click(screen.getByRole("button", { name: /Start run/i }));
    const dialog = screen.getByRole("alertdialog");
    expect(within(dialog).getByText(/Target project:/)).toBeInTheDocument();
    expect(call.mock.calls.some(([m]) => m === "engine.start")).toBe(false);

    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(call.mock.calls.some(([m]) => m === "engine.start")).toBe(false);

    await user.click(screen.getByRole("button", { name: /Start run/i }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Start run" }));
    await waitFor(() => expect(call.mock.calls.some(([m]) => m === "engine.start")).toBe(true));
    call.mockRestore();
  });
});
