import { GlassCard, Icon } from "../../design";
import type { EngineInventoryRow, InventoryRole } from "../../bridge/types";

const INVENTORY_ROLES: { id: InventoryRole; label: string }[] = [
  { id: "planner", label: "Plan" },
  { id: "coder", label: "Code" },
  { id: "triage", label: "Triage" },
  { id: "fixer", label: "Fix" },
  { id: "reviewer", label: "Review" },
];

interface CheckCellProps {
  ok: boolean;
  text: string;
}

/** A yes/no cell that always says why in words, so colour is never the only signal. */
function CheckCell({ ok, text }: CheckCellProps) {
  return (
    <td className="py-2.5 pr-3 align-top">
      <span className={`inline-flex items-start gap-1 ${ok ? "text-status-success" : "text-status-danger"}`}>
        <Icon name={ok ? "Check" : "X"} size={16} className="mt-px shrink-0" />
        <span className="sr-only">{ok ? "Yes" : "No"}: </span>
        <span className={ok ? "text-text-primary" : "text-text-secondary"}>{text}</span>
      </span>
    </td>
  );
}

interface InventoryTableProps {
  rows: EngineInventoryRow[];
  names: Record<string, string>;
}

export function InventoryTable({ rows, names }: InventoryTableProps) {
  const readyCount = rows.filter((r) => r.ready).length;
  return (
    <GlassCard title="Who can do what" icon="ListChecks">
      <p className="text-xs text-text-secondary">
        Which AI can plan, code, triage, fix and review right now, and what stops the others.{" "}
        <span className="text-text-primary">
          {readyCount} of {rows.length} ready.
        </span>
      </p>
      {rows.length === 0 ? (
        <p className="mt-3 text-xs text-text-muted">No engines configured yet.</p>
      ) : (
        <div className="mt-3 overflow-x-auto">
          <table className="w-full text-left text-xs">
            <caption className="sr-only">AI engines, their readiness checks and the roles each can take</caption>
            <thead className="border-b border-border-subtle text-text-secondary">
              <tr>
                <th scope="col" className="pb-2 pr-3 font-medium">AI</th>
                <th scope="col" className="pb-2 pr-3 font-medium">Installed</th>
                <th scope="col" className="pb-2 pr-3 font-medium">Signed in</th>
                <th scope="col" className="pb-2 pr-3 font-medium">Daily limit</th>
                {INVENTORY_ROLES.map((role) => (
                  <th key={role.id} scope="col" className="pb-2 pr-3 font-medium">
                    {role.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-border-subtle">
              {rows.map((row) => (
                <tr key={row.engineId}>
                  <th scope="row" className="py-2.5 pr-3 align-top font-normal">
                    <div className="font-semibold text-text-primary">{names[row.engineId] ?? row.engineId}</div>
                    <div className="font-mono text-text-muted">
                      {row.provider}
                      {row.model ? ` · ${row.model}` : ""}
                    </div>
                    {!row.enabled && <div className="text-text-muted">Turned off by you</div>}
                  </th>
                  <CheckCell ok={row.installed} text={row.installed ? "Yes" : "Not installed"} />
                  <CheckCell ok={row.signedInOk} text={row.signedIn} />
                  <CheckCell ok={row.limitOk} text={row.limit} />
                  {INVENTORY_ROLES.map((role) => {
                    const cell = row.roles[role.id];
                    const ok = Boolean(cell?.ok);
                    const text = ok ? cell?.reason || "Yes" : row.blocker && cell?.reason === row.blocker ? "No" : cell?.reason || "No";
                    return <CheckCell key={role.id} ok={ok} text={text} />;
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </GlassCard>
  );
}
