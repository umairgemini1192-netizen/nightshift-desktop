import { useEffect, useState } from "react";
import { useAppStore } from "../../app/store";
import type {
  LedgerErrors,
  LedgerScope,
  LedgerSummary,
  PhaseRunRecord,
  WeeklyHaltReport,
} from "../../bridge/types";
import { Button, EmptyState, GlassCard, PageHeader, Select, Skeleton, TextField } from "../../design";

const label = (value: string) => value.replace(/_/g, " ");
const duration = (seconds: number) => `${seconds.toLocaleString()} seconds`;

function Breakdown({ title, values, time = false }: { title: string; values: Record<string, number>; time?: boolean }) {
  const rows = Object.entries(values);
  return <GlassCard title={title} icon="BarChart3">
    {rows.length ? <ul className="flex flex-col gap-2">{rows.map(([key, value]) => <li key={key} className="text-sm text-text-primary">{label(key)}: {time ? duration(value) : value}</li>)}</ul> : <p className="text-sm text-text-secondary">No data recorded yet.</p>}
  </GlassCard>;
}

export default function LedgerPage() {
  const bridge = useAppStore((s) => s.bridge);
  const projectId = useAppStore((s) => s.snapshot.activeProjectId);
  const [scope, setScope] = useState<LedgerScope>("project");
  const [id, setId] = useState(projectId ?? "");
  const [query, setQuery] = useState<{ scope: LedgerScope; id: string } | null>(() => projectId ? { scope: "project", id: projectId } : null);
  const [summary, setSummary] = useState<LedgerSummary | null>(null);
  const [errors, setErrors] = useState<LedgerErrors | null>(null);
  const [phaseLog, setPhaseLog] = useState<PhaseRunRecord[]>([]);
  const [weeklyReport, setWeeklyReport] = useState<WeeklyHaltReport | null>(null);
  const [loading, setLoading] = useState(Boolean(projectId));
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    if (!query) return;
    let active = true;
    setLoading(true); setError("");
    const logParams =
      query.scope === "project"
        ? { projectId: query.id }
        : query.scope === "phase"
          ? { phaseId: query.id }
          : /^\d+$/.test(query.id)
            ? { runId: Number(query.id) }
            : { nightDate: query.id };
    const showWeeklyReport = query.scope === "project";
    Promise.all([
      bridge.call<LedgerSummary>("ledger.summary", query),
      bridge.call<LedgerErrors>("ledger.errors", query),
      bridge.call<PhaseRunRecord[]>("ledger.phase_log", logParams),
      showWeeklyReport
        ? bridge.call<WeeklyHaltReport>("ledger.weekly_report", { projectId: query.id, days: 7 })
        : Promise.resolve(null),
    ]).then(([nextSummary, nextErrors, nextLog, nextReport]) => {
      if (active) {
        setSummary(nextSummary);
        setErrors(nextErrors);
        setPhaseLog(nextLog ?? []);
        setWeeklyReport(nextReport ?? null);
      }
    }).catch((err: unknown) => {
      if (active) {
        setError(String(err));
        setSummary(null);
        setErrors(null);
        setPhaseLog([]);
        setWeeklyReport(null);
      }
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [bridge, query, revision]);

  const hasData = summary && (
    Object.keys(summary.time_seconds).length > 0 ||
    Object.keys(summary.errors_by_type).length > 0 ||
    Boolean(errors?.classified.length || errors?.unclassified.length) ||
    phaseLog.length > 0 ||
    Boolean(weeklyReport?.causes.length)
  );
  return <div className="flex flex-col gap-5">
    <PageHeader title="Time & errors" description="See where time went and review recorded errors." />
    <GlassCard title="Choose what to review" icon="Search">
      <div className="flex flex-col gap-3">
        <Select label="Scope" value={scope} onChange={(next) => { setScope(next); setId(""); }} options={[{ value: "phase", label: "Phase" }, { value: "night", label: "Night" }, { value: "project", label: "Project" }]} />
        <TextField label="ID" value={id} onChange={(event) => setId(event.target.value)} helperText={scope === "night" ? "Enter a run start event ID or UTC date (YYYY-MM-DD)." : `Enter the ${scope} ID.`} />
        <Button disabled={!id.trim()} onClick={() => { setLoading(true); setQuery({ scope, id: id.trim() }); }}>Show ledger</Button>
      </div>
    </GlassCard>
    {query && <p className="break-words text-sm text-text-secondary">Showing {query.scope}: {query.id}</p>}
    {!query ? <EmptyState icon="Clock" title="Choose a scope and ID" description="Enter an ID to see recorded time and errors." /> : loading ? <Skeleton lines={3} /> : error ? <GlassCard title="Could not load ledger" icon="AlertCircle"><p role="alert" className="text-sm text-status-danger">{error}</p><Button variant="secondary" onClick={() => setRevision((n) => n + 1)}>Retry</Button></GlassCard> : !hasData || !summary || !errors ? <EmptyState icon="Clock" title="No data yet" description="No time or errors have been recorded for this selection." actionLabel="Refresh" onAction={() => setRevision((n) => n + 1)} /> : <>
      <GlassCard title="Where the time went" icon="Clock">
        <div className="flex flex-col gap-2 text-sm text-text-primary">
          <p>Working: {summary.time_seconds.working === undefined ? "No time recorded" : duration(summary.time_seconds.working)}</p>
          <p>Waiting: {summary.time_seconds.waiting === undefined ? "No time recorded" : duration(summary.time_seconds.waiting)}</p>
          {summary.time_seconds.unknown !== undefined && <p>Unattributed: {duration(summary.time_seconds.unknown)}</p>}
        </div>
      </GlassCard>
      <Breakdown title="Time by kind" values={summary.time_by_kind} time />
      <Breakdown title="Errors by type" values={summary.errors_by_type} />
      <Breakdown title="Errors by engine" values={summary.errors_by_engine} />
      <GlassCard title="Repeat errors" icon="Repeat">
        {summary.repeat_errors.length ? <ul className="flex flex-col gap-2">{summary.repeat_errors.map((item) => <li key={`${item.error_type}:${item.signature}`} className="text-sm text-text-primary">{label(item.error_type)}: {item.signature} ({item.occurrences} occurrences)</li>)}</ul> : <p className="text-sm text-text-secondary">No repeat errors recorded yet.</p>}
      </GlassCard>
      {query.scope === "project" && (
        <GlassCard title="Weekly top halt causes" icon="AlertTriangle">
          {weeklyReport && weeklyReport.causes.length > 0 ? (
            <ol className="flex flex-col gap-3">
              {weeklyReport.causes.map((item) => (
                <li key={item.cause} className="rounded bg-surface-elevated/40 p-3 text-sm">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-text-primary">{item.title}</span>
                    <span className="text-xs text-text-secondary ns-tabular">{item.count} halts</span>
                  </div>
                  <p className="mt-1 text-xs text-text-secondary">{item.summary}</p>
                  <p className="mt-1.5 text-xs text-text-primary">Proposed fix: {item.proposed_fix}</p>
                </li>
              ))}
            </ol>
          ) : (
            <p className="text-sm text-text-secondary">No phase halts recorded in the last 7 days.</p>
          )}
        </GlassCard>
      )}
      <GlassCard title="Phase run log" icon="ListChecks">
        {phaseLog.length ? (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-border-subtle text-text-secondary">
                <tr>
                  <th scope="col" className="pb-2 font-medium">Phase</th>
                  <th scope="col" className="pb-2 font-medium">Engine</th>
                  <th scope="col" className="pb-2 font-medium">Reviewer</th>
                  <th scope="col" className="pb-2 font-medium">Retries</th>
                  <th scope="col" className="pb-2 font-medium">Minutes</th>
                  <th scope="col" className="pb-2 font-medium">Halt cause</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border-subtle text-text-primary">
                {phaseLog.map((rec) => (
                  <tr key={rec.phase_id}>
                    <td className="py-2 font-medium text-text-primary">{rec.phase_title}</td>
                    <td className="py-2 text-text-secondary">{rec.engine || "-"}</td>
                    <td className="py-2 text-text-secondary">{rec.reviewer || "None"}</td>
                    <td className="py-2 ns-tabular">{rec.retries}</td>
                    <td className="py-2 ns-tabular">{rec.minutes}</td>
                    <td className="py-2 text-text-secondary">{rec.halt_cause || "None"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="text-sm text-text-secondary">No phase runs recorded yet.</p>
        )}
      </GlassCard>
      <GlassCard title="Unclassified errors for review" icon="AlertCircle">
        {errors.unclassified.length ? <ul className="flex flex-col gap-2">{errors.unclassified.map((item, index) => <li key={`${item.source}:${index}`} className="break-words text-sm text-text-primary">{item.value || "No error value"} (source: {item.source}){typeof item.record.plain_text === "string" && item.record.plain_text ? `: ${item.record.plain_text}` : ""}</li>)}</ul> : <p className="text-sm text-text-secondary">No unclassified errors recorded yet.</p>}
      </GlassCard>
    </>}
  </div>;
}
