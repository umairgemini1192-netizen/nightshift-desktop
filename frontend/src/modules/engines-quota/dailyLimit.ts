import type { EngineItem } from "../../bridge/types";

/**
 * The real daily call limit the router applies: "max runs today" scaled by the weekly cap, so 5 runs
 * at 20% allows 1 call. Shown under the slider so the limit is never hidden.
 */
export function dailyLimitText(eng: EngineItem, weeklyPercent: number): string {
  const maxRuns = eng.budget?.max_runs_today;
  const used = eng.runsUsedToday ?? 0;
  const usedText = `${used} used today`;
  const runnerCap = eng.runnerCapAllowedToday;
  const plural = (n: number) => (n === 1 ? "call" : "calls");
  const runnerCapText = (n: number) => `Allows ${n} ${plural(n)} a day (set by the ${eng.runner} runner-wide limit). ${usedText}.`;
  if (weeklyPercent <= 0) {
    return `Allows 0 calls a day (weekly cap 0%). ${usedText}.`;
  }
  if (maxRuns === undefined || maxRuns === null) {
    return runnerCap !== undefined && runnerCap !== null ? runnerCapText(runnerCap) : `No daily call limit. ${usedText}.`;
  }
  const allowed = weeklyPercent > 0 ? Math.ceil((maxRuns * weeklyPercent) / 100 - 1e-9) : 0;
  if (runnerCap !== undefined && runnerCap !== null && runnerCap < allowed) {
    return runnerCapText(runnerCap);
  }
  return `Allows ${allowed} ${plural(allowed)} a day (${maxRuns} runs x ${weeklyPercent}%). ${usedText}.`;
}
