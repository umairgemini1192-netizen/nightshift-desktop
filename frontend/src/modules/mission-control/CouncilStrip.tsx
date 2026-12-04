import { Badge, type BadgeTone, GlassCard } from "../../design";
import type { CouncilRoleState, CouncilSessionData } from "../../bridge/types";
import { formatDuration } from "./liveModel";

const ROLE_LABEL: Record<CouncilRoleState["role"], string> = {
  draft: "Draft",
  critique: "Critique",
  final: "Final",
};

const STATE_TONE: Record<CouncilRoleState["state"], BadgeTone> = {
  waiting: "neutral",
  active: "info",
  done: "success",
  skipped: "warning",
};

const STATE_LABEL: Record<CouncilRoleState["state"], string> = {
  waiting: "Waiting",
  active: "Working",
  done: "Done",
  skipped: "Skipped",
};

const STATE_FILL: Record<CouncilRoleState["state"], string> = {
  waiting: "w-0",
  active: "w-1/2 motion-safe:animate-pulse",
  done: "w-full",
  skipped: "w-full",
};

const BAR_TONE: Record<CouncilRoleState["state"], string> = {
  waiting: "bg-border-subtle",
  active: "bg-accent-primary",
  done: "bg-status-success",
  skipped: "bg-status-warning",
};

function RoleCell({ role }: { role: CouncilRoleState }) {
  return (
    <div className="rounded-md border border-border-subtle bg-surface-raised p-3" data-testid="council-role">
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs uppercase tracking-wider text-text-muted">{ROLE_LABEL[role.role]}</p>
        <Badge tone={STATE_TONE[role.state]}>{STATE_LABEL[role.state]}</Badge>
      </div>
      <p className="mt-1 truncate text-sm font-semibold text-text-primary" title={role.model || role.name}>
        {role.name}
        {role.substituted && <span className="ml-1 text-xs font-normal text-status-warning">(stand-in)</span>}
      </p>
      <div
        className="mt-2 h-2 w-full overflow-hidden rounded-pill border border-border-subtle bg-surface-glass"
        aria-hidden="true"
      >
        <div className={`h-full rounded-pill ${BAR_TONE[role.state]} ${STATE_FILL[role.state]}`} />
      </div>
      <p className="mt-1 text-xs text-text-muted ns-tabular">
        {formatDuration(role.elapsedSeconds)} {"·"} ~{role.tokensEstimate.toLocaleString()} tokens
      </p>
    </div>
  );
}

/** The Planning Council (draft, critique, final) shown as a compact strip on the dashboard. */
export function CouncilStrip({ session, onOpen }: { session: CouncilSessionData; onOpen?: () => void }) {
  const roles = [session.roles.draft, session.roles.critique, session.roles.final];
  return (
    <GlassCard
      title="Planning council"
      icon="Sparkles"
      live={roles.some((r) => r.state === "active")}
      action={
        onOpen ? (
          <button
            type="button"
            onClick={onOpen}
            className="text-xs font-medium text-accent-primary underline rounded-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
          >
            Open Plan Studio
          </button>
        ) : undefined
      }
    >
      <p className="mb-3 truncate text-xs text-text-secondary" title={session.goal}>
        {session.goal}
      </p>
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3" role="list" aria-label="Council roles">
        {roles.map((role) => (
          <div role="listitem" key={role.role}>
            <RoleCell role={role} />
          </div>
        ))}
      </div>
    </GlassCard>
  );
}
