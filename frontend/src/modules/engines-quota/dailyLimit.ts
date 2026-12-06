import type { EngineItem } from "../../bridge/types";

/**
 * The real daily call limit the router applies: "max runs today" scaled by the weekly cap, so 5 runs
 * at 20% allows 1 call. Shown under the slider so the limit is never hidden.
 */
export function dailyLimitText(eng: EngineItem, weeklyPercent: number): string {
  const maxRuns = eng.budget?.max_runs_today;
  const used = eng.runsUsedToday ?? 0;
  const usedText = `${used} used today`;
  if (maxRuns === undefined || maxRuns === null) {
    return `No daily call limit. ${usedText}.`;
  }
  const allowed = weeklyPercent > 0 ? Math.ceil((maxRuns * weeklyPercent) / 100 - 1e-9) : 0;
  const calls = allowed === 1 ? "call" : "calls";
  return `Allows ${allowed} ${calls} a day (${maxRuns} runs x ${weeklyPercent}%). ${usedText}.`;
}
