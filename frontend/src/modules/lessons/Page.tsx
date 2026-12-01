import { useCallback, useEffect, useState } from "react";
import { useAppStore } from "../../app/store";
import type { Lesson, LessonRepeatRate } from "../../bridge/types";
import { Badge, Button, ConfirmDialog, EmptyState, GlassCard, PageHeader, Select, Skeleton, TextField } from "../../design";

type Filter = "all" | "check" | "lesson" | "archived";

export default function LessonsPage() {
  const bridge = useAppStore((s) => s.bridge);
  const [lessons, setLessons] = useState<Lesson[]>([]);
  const [rate, setRate] = useState<LessonRepeatRate | null>(null);
  const [filter, setFilter] = useState<Filter>("all");
  const [tag, setTag] = useState("");
  const [appliedTag, setAppliedTag] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [requester, setRequester] = useState("");
  const [owner, setOwner] = useState("");
  const [pending, setPending] = useState<Record<string, string>>({});
  const [confirm, setConfirm] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [rows, result] = await Promise.all([
        bridge.call<Lesson[]>("lessons.list", { status: filter === "archived" ? "archived" : "active", ...(appliedTag ? { tag: appliedTag } : {}) }),
        bridge.call<LessonRepeatRate>("lessons.repeatRate"),
      ]);
      setLessons(rows);
      setRate(result);
    } catch (err) {
      setError(String(err));
      setRate(null);
    } finally { setLoading(false); }
  }, [bridge, filter, appliedTag]);
  useEffect(() => { void load(); }, [load]);

  const request = async (id: string) => {
    if (!reason.trim() || !requester.trim()) { setActionError("Enter your name and a reason."); return; }
    setBusy(true); setActionError("");
    try {
      const result = await bridge.call<{ requestId: string }>("lessons.requestArchive", { lessonId: id, requestedBy: requester.trim() });
      setPending((old) => ({ ...old, [id]: result.requestId }));
      setSelected(null); setReason("");
    } catch (err) { setActionError(String(err)); } finally { setBusy(false); }
  };
  const approve = async () => {
    if (!confirm || !owner.trim()) { setActionError("Enter the owner's name."); setConfirm(null); return; }
    setBusy(true); setActionError("");
    try {
      await bridge.call("lessons.approveArchive", { requestId: pending[confirm], owner: owner.trim() });
      setPending((old) => { const next = { ...old }; delete next[confirm]; return next; });
      setConfirm(null);
      await load();
    } catch (err) { setConfirm(null); setActionError(String(err)); } finally { setBusy(false); }
  };
  const visible = lessons.filter((item) => filter === "check" || filter === "lesson" ? item.kind === filter : true);
  return (
    <div className="flex flex-col gap-5">
      <PageHeader title="Lessons" description="Review checks and lessons from earlier work." />
      <GlassCard title="Repeat-mistake rate" icon="BarChart3">
        {loading ? <Skeleton /> : rate ? <p className="text-sm text-text-primary">{rate.occurrences ? `${(rate.rate * 100).toFixed(1)}% (${rate.repeats} of ${rate.occurrences} occurrences)` : "No occurrences recorded yet."}</p> : <p className="text-sm text-text-secondary">Rate unavailable.</p>}
      </GlassCard>
      <GlassCard title="Filter lessons" icon="Search">
        <div className="flex flex-col gap-3">
          <Select label="Status" value={filter} onChange={setFilter} options={[{ value: "all", label: "All active" }, { value: "check", label: "Check" }, { value: "lesson", label: "Lesson" }, { value: "archived", label: "Archived" }]} />
          <TextField label="Tag" value={tag} onChange={(e) => setTag(e.target.value)} />
          <Button variant="secondary" onClick={() => setAppliedTag(tag.trim())}>Apply tag filter</Button>
        </div>
      </GlassCard>
      <p className="text-sm text-text-secondary">Archive reasons are not saved by the current service. Pending requests can only be approved here during this visit.</p>
      {actionError && <p role="alert" className="text-sm text-status-danger">{actionError}</p>}
      {loading ? <Skeleton lines={3} /> : error ? <GlassCard title="Could not load lessons" icon="AlertCircle"><p role="alert" className="text-sm text-status-danger">{error}</p><Button variant="secondary" onClick={() => void load()}>Retry</Button></GlassCard> : visible.length === 0 ? <EmptyState icon="ListChecks" title="No lessons found" description="Try another filter or check again later." actionLabel="Refresh" onAction={() => void load()} /> : visible.map((item) => (
        <GlassCard key={item.id} title={item.kind === "check" ? "Check" : "Lesson"} icon="ListChecks">
          <div className="flex flex-col gap-3">
            <p className="text-sm text-text-primary">{item.text}</p>
            <div className="flex flex-wrap gap-2"><Badge>{item.archived_at ? "Archived" : pending[item.id] ? "Awaiting approval" : "Active"}</Badge>{Object.entries(item.tags).flatMap(([key, values]) => values.map((value) => <Badge key={`${key}:${value}`}>{key}: {value}</Badge>))}</div>
            {!item.archived_at && !pending[item.id] && selected !== item.id && <Button variant="secondary" onClick={() => { setSelected(item.id); setActionError(""); }}>Request archive</Button>}
            {selected === item.id && <><TextField label="Your name" value={requester} onChange={(e) => setRequester(e.target.value)} /><TextField label="Reason for archive" value={reason} onChange={(e) => setReason(e.target.value)} helperText="This reason is required here but is not saved by the service." /><Button loading={busy} onClick={() => void request(item.id)}>Submit request</Button><Button variant="ghost" onClick={() => setSelected(null)}>Cancel</Button></>}
            {pending[item.id] && <><TextField label="Owner name" value={owner} onChange={(e) => setOwner(e.target.value)} /><Button variant="secondary" onClick={() => { if (!owner.trim()) { setActionError("Enter the owner's name."); return; } setConfirm(item.id); }}>Approve archive</Button></>}
          </div>
        </GlassCard>
      ))}
      <ConfirmDialog open={confirm !== null} title="Approve archive?" description="This lesson will be archived and excluded from active lessons." confirmLabel="Approve archive" confirmVariant="primary" loading={busy} onConfirm={() => void approve()} onCancel={() => setConfirm(null)} />
    </div>
  );
}
