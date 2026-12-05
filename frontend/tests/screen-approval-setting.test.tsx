import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import SettingsPage from "../src/modules/settings/Page";

describe("Screen changes approval setting", () => {
  it("defaults to Ask me and saves Automatic only when the owner picks it", async () => {
    const user = userEvent.setup();
    const bridge = useAppStore.getState().bridge;
    const call = vi.spyOn(bridge, "call");
    render(
      <MemoryRouter>
        <SettingsPage />
      </MemoryRouter>,
    );

    const ask = await screen.findByRole("radio", { name: "Ask me" });
    expect(ask).toHaveAttribute("aria-checked", "true");
    expect(screen.getByText(/waits for you to approve them/i)).toBeInTheDocument();
    expect(call.mock.calls.some(([m]) => m === "settings.setScreenApproval")).toBe(false);

    await user.click(screen.getByRole("radio", { name: "Automatic" }));
    await waitFor(() => {
      expect(call.mock.calls.some(([m, a]) => m === "settings.setScreenApproval" && (a as { mode?: string })?.mode === "auto")).toBe(true);
    });
    expect(screen.getByRole("radio", { name: "Automatic" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByText(/independent AI reviewer checks/i)).toBeInTheDocument();
    call.mockRestore();
  });
});
