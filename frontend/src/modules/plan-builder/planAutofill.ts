import type { PlanPhase } from "../../bridge/types";

/** The phase fields Plan Builder can work out from the prompt alone. */
export type AutoField = "title" | "branch" | "ladder" | "timeout_minutes" | "depends_on";
export const AUTO_FIELDS: AutoField[] = ["title", "branch", "ladder", "timeout_minutes", "depends_on"];

export interface PhaseGuess {
  title: string;
  branch: string;
  ladder: string;
  timeout_minutes: number;
  depends_on: string[];
}

const LADDER_RULES: Array<{ ladder: string; words: RegExp }> = [
  { ladder: "ci_fix", words: /\b(ci|circleci|pipeline|failing (test|build|check)s?|flaky|red build|build (is )?broken)\b/i },
  { ladder: "review", words: /\b(security|auth(entication|orization)?|permissions?|payments?|billing|migration|encrypt\w*|secrets?|credentials?|governance)\b/i },
  { ladder: "docs", words: /\b(docs?|documentation|readme|changelog|guide|write[- ]?up)\b/i },
  { ladder: "ui", words: /\b(ui|ux|screen|page|layout|design|button|widget|dashboard|card|theme|dark mode|css|style|icon|animation|dialog|modal)\b/i },
];

const STOP_WORDS = new Set([
  "a", "an", "the", "and", "or", "to", "of", "for", "in", "on", "with", "so", "that", "this", "it", "is", "be",
  "please", "make", "add", "should", "can", "we", "i", "my", "our", "into", "from", "when", "then",
]);

function phaseNumber(id: string): string {
  const match = /(\d+[a-z]?)$/i.exec(id);
  return match ? match[1] : id;
}

/** The first meaningful line of the prompt, without markdown markers, cut to a readable length. */
export function summaryLine(prompt: string): string {
  const line =
    prompt
      .split(/\r?\n/)
      .map((l) => l.replace(/^\s*(#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s*)/, "").replace(/[*_`]/g, "").trim())
      .find((l) => l.length > 0) ?? "";
  const firstSentence = line.split(/(?<=[.!?])\s/)[0].replace(/[.!?:;,]+$/, "");
  if (firstSentence.length <= 64) return firstSentence;
  const cut = firstSentence.slice(0, 64);
  const lastSpace = cut.lastIndexOf(" ");
  return `${(lastSpace > 32 ? cut.slice(0, lastSpace) : cut).trimEnd()}…`;
}

export function slugWords(text: string, maxWords = 5): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9\s-]/g, " ")
    .split(/[\s-]+/)
    .filter((w) => w && !STOP_WORDS.has(w))
    .slice(0, maxWords)
    .join("-");
}

export function guessLadder(prompt: string): string {
  return LADDER_RULES.find((rule) => rule.words.test(prompt))?.ladder ?? "backend";
}

/** Longer and multi-part prompts get more time; a few words like "small" or "quick" shorten it. */
export function guessTimeout(prompt: string): number {
  const text = prompt.trim();
  if (/\b(tiny|typo|small|quick|one[- ]line|rename)\b/i.test(text) && text.length < 600) return 45;
  const bullets = text.split(/\r?\n/).filter((l) => /^\s*([-*+]|\d+[.)])\s+/.test(l)).length;
  if (text.length > 2500 || bullets >= 8) return 150;
  if (text.length > 1000 || bullets >= 4) return 120;
  if (text.length > 300) return 90;
  return 60;
}

/** Phases named in the prompt ("after p17", "needs p3") plus the phase just before this one in the list. */
export function guessDependencies(prompt: string, phaseId: string, ordered: PlanPhase[]): string[] {
  const known = new Set(ordered.map((p) => p.id));
  const named = [...prompt.matchAll(/\b(p\d+[a-z]?)\b/gi)]
    .map((m) => m[1].toLowerCase())
    .filter((id) => id !== phaseId.toLowerCase() && known.has(id));
  const active = ordered.filter((p) => !p.retired_at);
  const index = active.findIndex((p) => p.id === phaseId);
  const previous = index > 0 ? active[index - 1].id : null;
  const out = [...new Set(named)];
  if (out.length === 0 && previous) out.push(previous);
  return out;
}

/** Everything Plan Builder can fill in from the prompt. Empty prompts give the placeholders back. */
export function guessFromPrompt(prompt: string, phase: PlanPhase, ordered: PlanPhase[]): PhaseGuess {
  const summary = summaryLine(prompt);
  const n = phaseNumber(phase.id);
  const slug = slugWords(summary);
  return {
    title: summary ? `Phase ${n}: ${summary}` : `Phase ${n}: New Feature`,
    branch: slug ? `feat/${phase.id}-${slug}` : `feat/${phase.id}`,
    ladder: summary ? guessLadder(prompt) : phase.ladder,
    timeout_minutes: summary ? guessTimeout(prompt) : phase.timeout_minutes,
    depends_on: guessDependencies(prompt, phase.id, ordered),
  };
}
