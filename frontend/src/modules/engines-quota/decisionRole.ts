import type { RouterDecision } from "../../bridge/types";

const ROLE_WORDS: Record<string, string> = {
  planner: "Planning",
  coder: "Coding",
  implementer: "Coding",
  triage: "Triage",
  fixer: "Fixing",
  review_fixer: "Fixing review findings",
  reviewer: "Review",
};

/** "Review · openai · gpt-5" for a routing decision; empty for older decisions with no role saved. */
export function decisionRoleText(dec: Pick<RouterDecision, "role" | "provider" | "model">): string {
  const role = (dec.role ?? "").trim();
  if (!role) return "";
  const parts = [ROLE_WORDS[role] ?? role, (dec.provider ?? "").trim(), (dec.model ?? "").trim()];
  return parts.filter(Boolean).join(" · ");
}
