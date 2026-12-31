import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { useAppStore } from "../src/app/store";
import { SCENARIO_FIXTURES } from "../src/bridge/fixtures";
import { MockBridge } from "../src/bridge/mockBridge";
import MissionControlPage from "../src/modules/mission-control/Page";

describe("STOP.flag plain-English UI", () => {
  it("shows a plain-English banner when STOP.flag is present in the data folder", () => {
    const bridge = new MockBridge("idle");
    useAppStore.setState({
      bridge,
      snapshot: {
        ...SCENARIO_FIXTURES.idle,
        stopFlagPresent: true,
      },
    });

    render(
      <MemoryRouter>
        <MissionControlPage />
      </MemoryRouter>,
    );

    const banner = screen.getByTestId("stop-flag-banner");
    expect(banner).toHaveTextContent(
      "STOP.flag is in the Night-Shift data folder. New work will not start, and removing the file will not resume automatically.",
    );
    expect(banner.textContent).not.toContain("!");
  });

  it("shows the parked STOP.flag reason in Needs your attention", async () => {
    const user = userEvent.setup();
    const bridge = new MockBridge("failure");
    useAppStore.setState({
      bridge,
      snapshot: {
        ...SCENARIO_FIXTURES.failure,
        stopFlagPresent: true,
        deck: {
          ...SCENARIO_FIXTURES.failure.deck!,
          needs_you_total: 1,
          needs_you: [
            {
              phase_id: "p1",
              plan_id: "plan-1",
              headline: "Phase p1 is parked",
              detail: "Stopped by STOP.flag in the Night-Shift data folder. Removing the file does not auto-resume; remove STOP.flag and resume when ready.",
              action: "Remove STOP.flag and resume",
              action_kind: "resume_run",
              dismissable: true,
            },
          ],
        },
      },
    });

    render(
      <MemoryRouter>
        <MissionControlPage />
      </MemoryRouter>,
    );

    await user.click(screen.getByTestId("attention-indicator"));
    expect(screen.getByText(/Stopped by STOP\.flag in the Night-Shift data folder/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove STOP.flag and resume" })).toBeInTheDocument();
  });

  it("exposes stopFlagPresent in MockBridge snapshot and engine.status", async () => {
    const bridge = new MockBridge("idle");
    const snap = await bridge.call<{ stopFlagPresent?: boolean }>("app.snapshot");
    const status = await bridge.call<{ stopFlagPresent?: boolean }>("engine.status");
    expect(snap.stopFlagPresent).toBe(false);
    expect(status.stopFlagPresent).toBe(false);
  });
});
