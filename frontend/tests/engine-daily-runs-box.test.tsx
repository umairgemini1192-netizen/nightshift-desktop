import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import EnginesQuotaPage from "../src/modules/engines-quota/Page";

const LABEL = "Daily runs for Claude Code";

function renderPage() {
  return render(
    <MemoryRouter>
      <EnginesQuotaPage />
    </MemoryRouter>,
  );
}

describe("Daily runs box", () => {
  afterEach(() => vi.restoreAllMocks());

  it("saves on blur, keeps the weekly cap, and rounds into range", async () => {
    const user = userEvent.setup();
    const call = vi.spyOn(useAppStore.getState().bridge, "call");
    renderPage();
    const box = await screen.findByLabelText(LABEL);
    expect(box).toHaveValue(5);
    await user.clear(box);
    await user.type(box, "999");
    await user.tab();
    await waitFor(() => expect(call.mock.calls.some(([m]) => m === "engines.update")).toBe(true));
    const update = call.mock.calls.find(([m]) => m === "engines.update")?.[1] as {
      id: string;
      budget: { max_runs_today: number; weekly_percent?: number };
    };
    expect(update.id).toBe("claude");
    expect(update.budget.max_runs_today).toBe(200);
    expect(update.budget.weekly_percent).toBe(20);
    // The field shows what was actually saved, not what was typed.
    await waitFor(() => expect(screen.getByLabelText(LABEL)).toHaveValue(5));
  });

  it("fetches the Who can do what table again after a daily limit change", async () => {
    const user = userEvent.setup();
    const call = vi.spyOn(useAppStore.getState().bridge, "call");
    renderPage();
    const box = await screen.findByLabelText(LABEL);
    await waitFor(() => expect(call.mock.calls.filter(([m]) => m === "engines.inventory")).toHaveLength(1));
    await user.clear(box);
    await user.type(box, "7");
    await user.tab();
    await waitFor(() => expect(call.mock.calls.filter(([m]) => m === "engines.inventory")).toHaveLength(2));
  });

  it("does not save when the value is unchanged or invalid", async () => {
    const user = userEvent.setup();
    const call = vi.spyOn(useAppStore.getState().bridge, "call");
    renderPage();
    const box = await screen.findByLabelText(LABEL);
    await user.click(box);
    await user.tab();
    await user.clear(box);
    await user.tab();
    expect(call.mock.calls.some(([m]) => m === "engines.update")).toBe(false);
  });

  it("shows an error on the field when the save fails", async () => {
    const user = userEvent.setup();
    const bridge = useAppStore.getState().bridge;
    const original = bridge.call.bind(bridge);
    vi.spyOn(bridge, "call").mockImplementation(((method: string, payload?: unknown) =>
      method === "engines.update" ? Promise.reject(new Error("boom")) : original(method, payload as never)) as never);
    renderPage();
    const box = await screen.findByLabelText(LABEL);
    await user.clear(box);
    await user.type(box, "8");
    await user.tab();
    expect(await screen.findByText("Could not save. Try again.")).toBeInTheDocument();
    expect(screen.getByLabelText(LABEL)).toHaveAttribute("aria-invalid", "true");
  });
});
