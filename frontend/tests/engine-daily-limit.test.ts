import { describe, expect, it } from "vitest";

import type { EngineItem } from "../src/bridge/types";
import { dailyLimitText } from "../src/modules/engines-quota/dailyLimit";

const engine = (budget: Record<string, number> | undefined, used = 0): EngineItem => ({
  id: "claude",
  runner: "claude",
  name: "Claude Code",
  model: "sonnet",
  effort: "medium",
  costTier: "gold",
  state: "ready",
  quotaUsedPct: 0,
  skills: {},
  budget,
  runsUsedToday: used,
});

describe("dailyLimitText", () => {
  it("shows the real limit the router applies: 5 runs at 20% is 1 call", () => {
    expect(dailyLimitText(engine({ max_runs_today: 5, weekly_percent: 20 }, 1), 20)).toBe(
      "Allows 1 call a day (5 runs x 20%). 1 used today.",
    );
  });

  it("follows the slider while it moves", () => {
    expect(dailyLimitText(engine({ max_runs_today: 5 }), 100)).toBe("Allows 5 calls a day (5 runs x 100%). 0 used today.");
    expect(dailyLimitText(engine({ max_runs_today: 5 }), 30)).toBe("Allows 2 calls a day (5 runs x 30%). 0 used today.");
  });

  it("shows a stricter runner-wide cap, which the router also enforces", () => {
    const eng = { ...engine({ max_runs_today: 5 }, 1), runnerCapAllowedToday: 1 };
    expect(dailyLimitText(eng, 100)).toBe("Allows 1 call a day (set by the claude runner-wide limit). 1 used today.");
    expect(dailyLimitText({ ...eng, runnerCapAllowedToday: 9 }, 100)).toBe(
      "Allows 5 calls a day (5 runs x 100%). 1 used today.",
    );
  });

  it("shows zero calls at a 0% weekly cap, even with no run cap", () => {
    expect(dailyLimitText(engine({ weekly_percent: 0 }), 0)).toBe("Allows 0 calls a day (weekly cap 0%). 0 used today.");
  });

  it("says when there is no daily cap", () => {
    expect(dailyLimitText(engine({ weekly_percent: 100 }, 3), 100)).toBe("No daily call limit. 3 used today.");
  });
});
