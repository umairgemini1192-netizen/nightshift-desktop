import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { useAppStore } from "../src/app/store";
import { SCENARIO_FIXTURES } from "../src/bridge/fixtures";
import { MockBridge } from "../src/bridge/mockBridge";
import MissionControlPage from "../src/modules/mission-control/Page";

describe("AI usage tonight card", () => {
  it("shows real call and token counts per engine instead of a budget percentage", async () => {
    const snapshot = {
      ...SCENARIO_FIXTURES.idle,
      deck: {
        ...SCENARIO_FIXTURES.idle.deck!,
        usage_tonight: {
          agy: { invocations: 12, tokens: 340_000 },
          codex: { invocations: 1, tokens: 0 },
        },
        handoff_count: 2,
      },
    };
    useAppStore.setState({ bridge: new MockBridge("idle"), snapshot });

    render(
      <MemoryRouter>
        <MissionControlPage />
      </MemoryRouter>,
    );

    const agy = await screen.findByTestId("usage-row-agy");
    expect(within(agy).getByText("12 calls · ~340k tokens (estimate)")).toBeInTheDocument();
    expect(within(screen.getByTestId("usage-row-codex")).getByText("1 call")).toBeInTheDocument();
    expect(within(screen.getByTestId("usage-row-gemini")).getByText("No calls tonight")).toBeInTheDocument();
    expect(screen.queryByText(/budget used/)).not.toBeInTheDocument();
  });
});
