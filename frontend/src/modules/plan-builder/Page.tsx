import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Badge,
  Button,
  Checkbox,
  CodeEditor,
  ConfirmDialog,
  EmptyState,
  GlassCard,
  Icon,
  PageHeader,
  Select,
  TextField,
  Toggle,
} from "../../design";
import type { PlanPhase } from "../../bridge/types";
import { useAppStore } from "../../app/store";
import { AUTO_FIELDS, type AutoField, guessFromPrompt } from "./planAutofill";

const LADDER_OPTIONS = [
  { value: "backend", label: "Backend (Antigravity -> Gemini -> Codex -> Claude)" },
  { value: "ui", label: "UI & Design (Antigravity -> Gemini -> Claude)" },
  { value: "review", label: "Risk Review (Gemini -> Codex -> Claude)" },
  { value: "ci_fix", label: "CI Self-Healing (Codex -> Gemini -> Claude)" },
  { value: "docs", label: "Documentation (Gemini -> Codex)" },
  { value: "default", label: "Default Failover Ladder" },
];

const ENGINE_OPTIONS = [
  { value: "Qwen Code", label: "Qwen Code (Economy)" },
  { value: "DeepSeek", label: "DeepSeek (Economy)" },
  { value: "Antigravity", label: "Antigravity (Standard)" },
  { value: "Gemini CLI", label: "Gemini CLI (Standard)" },
  { value: "Codex CLI", label: "Codex CLI (Standard)" },
  { value: "Claude Code", label: "Claude Code (Gold, Token-Metered)" },
];

const EFFORT_OPTIONS = [
  { value: "low", label: "Low effort" },
  { value: "medium", label: "Medium effort (default)" },
  { value: "high", label: "High effort" },
];

const DEFAULT_PHASE_TITLE = /^Phase \d+: New Feature$/;

export default function PlanBuilderPage() {
  const bridge = useAppStore((s) => s.bridge);
  const snapshotProjects = useAppStore((s) => s.snapshot.projects);
  const activeProjectId = useAppStore((s) => s.snapshot.activeProjectId);
  const pushToast = useAppStore((s) => s.pushToast);
  const refreshSnapshot = useAppStore((s) => s.refreshSnapshot);
  const runState = useAppStore((s) => s.snapshot.runState);
  const runningNow = useAppStore((s) => s.snapshot.runningNow);
  const activePhaseTitle = useAppStore((s) => s.snapshot.activePhaseTitle);
  const navigate = useNavigate();
  const [starting, setStarting] = useState(false);
  const [pauseBusy, setPauseBusy] = useState(false);
  const [leaveConfirm, setLeaveConfirm] = useState(false);
  const [resumeConfirm, setResumeConfirm] = useState(false);
  const runActive = runState === "running" || runState === "waiting" || runState === "cooling";
  const runPaused = runState === "paused";

  // Fields of each phase that still follow its prompt. New phases start with all of them; a field the owner
  // types into stops following. Phases loaded from the saved plan keep their saved values.
  const [autoFields, setAutoFields] = useState<Record<string, AutoField[]>>({});

  const [plan, setPlan] = useState<{ id: string; title: string; project_id?: string; goal?: string } | null>(null);
  const [phases, setPhases] = useState<PlanPhase[]>([]);
  // What the screen looked like when it was last loaded or saved. Any difference means unsaved changes.
  const [baseline, setBaseline] = useState<string>("[]");
  const [savedIds, setSavedIds] = useState<Set<string>>(new Set());
  const [showRetired, setShowRetired] = useState(false);
  const [retireTarget, setRetireTarget] = useState<PlanPhase | null>(null);
  const setUnsavedPlanChanges = useAppStore((s) => s.setUnsavedPlanChanges);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [selectedPhases, setSelectedPhases] = useState<Set<string>>(new Set());
  const [draggedIndex, setDraggedIndex] = useState<number | null>(null);

  const [validationProblems, setValidationProblems] = useState<string[] | null>(null);
  const [isValidated, setIsValidated] = useState(false);
  const [loading, setLoading] = useState(false);
  const [customLadderNames, setCustomLadderNames] = useState<string[]>([]);

  // Which project a new phase or a run would go to has to be confirmed first.
  const [confirmTarget, setConfirmTarget] = useState<"add" | "start" | null>(null);
  const selectTitleNext = useRef(false);

  // Modals
  const [showImportModal, setShowImportModal] = useState(false);
  const [importJson, setImportJson] = useState("");
  const [showExportModal, setShowExportModal] = useState(false);
  const [exportJson, setExportJson] = useState("");

  // Bulk implementer assignment
  const [bulkEngine, setBulkEngine] = useState("Antigravity");
  const [bulkModel, setBulkModel] = useState("gemini-4-neon");
  const [bulkEffort, setBulkEffort] = useState("medium");

  const loadPlan = useCallback(async () => {
    try {
      setLoading(true);
      const [res, laddersRes] = await Promise.all([
        bridge.call<{ plan?: { id: string; title: string; project_id?: string; goal?: string }; phases?: PlanPhase[] }>("plan.get"),
        bridge.call<{ ladders?: Record<string, unknown> }>("engines.getLadders").catch(() => null),
      ]);
      if (laddersRes?.ladders) {
        setCustomLadderNames(Object.keys(laddersRes.ladders));
      }
      setPlan(res?.plan ?? null);
      const loaded = (res?.phases ?? []).map((phase) => ({
        ...phase,
        prompt: phase.prompt ?? "",
        depends_on: phase.depends_on ?? JSON.parse((phase as PlanPhase & { depends_on_json?: string }).depends_on_json ?? "[]"),
        auto_merge: Boolean(phase.auto_merge),
        release_after_merge: Boolean(phase.release_after_merge),
        require_codex_review: phase.require_codex_review ?? true,
        force_rerun: Boolean(phase.force_rerun),
      }));
      setPhases(loaded);
      setBaseline(JSON.stringify(loaded));
      setSavedIds(new Set(loaded.map((p) => p.id)));
      setSelectedId((current) => current ?? loaded[0]?.id ?? null);
    } catch (err) {
      pushToast({
        title: "Could not load plan",
        description: String(err),
        tone: "danger",
      });
    } finally {
      setLoading(false);
    }
  }, [bridge, pushToast]);

  useEffect(() => {
    void loadPlan();
  }, [loadPlan]);

  const visiblePhases = showRetired ? phases : phases.filter((p) => !p.retired_at);
  const retiredCount = phases.filter((p) => p.retired_at).length;
  const activePhase = visiblePhases.find((p) => p.id === selectedId) ?? visiblePhases[0] ?? null;

  const dirty = JSON.stringify(phases) !== baseline;
  useEffect(() => {
    setUnsavedPlanChanges(dirty);
  }, [dirty, setUnsavedPlanChanges]);
  useEffect(() => () => setUnsavedPlanChanges(false), [setUnsavedPlanChanges]);
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  const updateActivePhase = (updates: Partial<PlanPhase>) => {
    if (!activePhase) return;
    setPhases((prev) =>
      prev.map((p) => (p.id === activePhase.id ? { ...p, ...updates } : p)),
    );
  };

  /** The owner typed into a detail field: it keeps their value and stops following the prompt. */
  const editDetail = (field: AutoField, updates: Partial<PlanPhase>) => {
    if (!activePhase) return;
    const id = activePhase.id;
    setAutoFields((prev) => (prev[id] ? { ...prev, [id]: prev[id].filter((f) => f !== field) } : prev));
    updateActivePhase(updates);
  };

  const applyGuess = (phase: PlanPhase, prompt: string, fields: AutoField[]) => {
    const ordered = phases.map((p) => (p.id === phase.id ? { ...p, prompt } : p));
    const guess = guessFromPrompt(prompt, { ...phase, prompt }, ordered);
    const updates: Partial<PlanPhase> = { prompt };
    for (const field of fields) {
      (updates as Record<string, unknown>)[field] = guess[field];
    }
    setPhases((prev) => prev.map((p) => (p.id === phase.id ? { ...p, ...updates } : p)));
  };

  /** Writing the prompt fills title, branch, ladder, time limit and dependencies that still follow it. */
  const handlePromptChange = (prompt: string) => {
    if (!activePhase) return;
    applyGuess(activePhase, prompt, autoFields[activePhase.id] ?? []);
  };

  /** Refill every detail from the prompt and let them follow it again. */
  const fillFromPrompt = () => {
    if (!activePhase) return;
    setAutoFields((prev) => ({ ...prev, [activePhase.id]: [...AUTO_FIELDS] }));
    applyGuess(activePhase, activePhase.prompt ?? "", AUTO_FIELDS);
  };

  const movePhase = (fromIndex: number, toIndex: number) => {
    if (toIndex < 0 || toIndex >= visiblePhases.length) return;
    const fromId = visiblePhases[fromIndex]?.id;
    const toId = visiblePhases[toIndex]?.id;
    if (!fromId || !toId) return;
    setPhases((prev) => {
      const next = [...prev];
      const [item] = next.splice(next.findIndex((p) => p.id === fromId), 1);
      next.splice(next.findIndex((p) => p.id === toId) + (toIndex > fromIndex ? 1 : 0), 0, item);
      return next.map((p, idx) => ({ ...p, position: idx }));
    });
  };

  const handleValidate = async () => {
    try {
      const res = await bridge.call<{ valid: boolean; problems: string[] }>("plan.validate", {
        phases,
      });
      setIsValidated(true);
      setValidationProblems(res?.problems ?? []);
      if (res?.valid) {
        pushToast({
          title: "Plan is valid",
          description: "All phase dependencies, ladders, and branches checked cleanly.",
          tone: "success",
        });
      } else {
        pushToast({
          title: "Plan validation findings",
          description: `Found ${res?.problems?.length ?? 0} issue(s) in the plan DAG.`,
          tone: "warning",
        });
      }
    } catch (err) {
      pushToast({
        title: "Validation failed",
        description: String(err),
        tone: "danger",
      });
    }
  };

  const handlePauseResume = async () => {
    // Resuming runs the saved phases, so unsaved edits must be saved (or kept back) first.
    if (runPaused && dirty) {
      setResumeConfirm(true);
      return;
    }
    await pauseOrResume();
  };

  const saveThenResume = async () => {
    setResumeConfirm(false);
    setPauseBusy(true);
    try {
      const valRes = await bridge.call<{ valid: boolean; problems: string[] }>("plan.validate", { phases });
      if (!valRes?.valid) {
        setIsValidated(true);
        setValidationProblems(valRes?.problems ?? []);
        pushToast({
          title: "Cannot resume yet",
          description: "Fix validation problems, then resume.",
          tone: "danger",
        });
        return;
      }
      const targetPlan = plan ?? { id: "active_plan", title: "Continuous Delivery Plan" };
      const saved = await bridge.call<{ planId?: string; projectId?: string }>("plan.save", {
        plan: targetPlan,
        phases,
      });
      const resolvedPlan = {
        ...targetPlan,
        id: saved?.planId ?? targetPlan.id,
        project_id: saved?.projectId ?? targetPlan.project_id,
      };
      setPlan(resolvedPlan);
      setBaseline(JSON.stringify(phases));
      setSavedIds(new Set(phases.map((p) => p.id)));
      await bridge.call("engine.resume", { projectId: resolvedPlan.project_id ?? activeProjectId, planId: resolvedPlan.id });
      await refreshSnapshot();
    } catch (err) {
      pushToast({ title: "Could not resume", description: String(err), tone: "danger" });
    } finally {
      setPauseBusy(false);
    }
  };

  const pauseOrResume = async () => {
    setPauseBusy(true);
    try {
      await bridge.call(runPaused ? "engine.resume" : "engine.pause", {
        projectId: plan?.project_id ?? activeProjectId,
        // Resume must continue the plan that was started, not the project's oldest plan.
        planId: plan?.id,
      });
      await refreshSnapshot();
    } catch (err) {
      pushToast({ title: runPaused ? "Could not resume" : "Could not pause", description: String(err), tone: "danger" });
    } finally {
      setPauseBusy(false);
    }
  };

  const handleStartRun = async () => {
    setStarting(true);
    try {
      await startRun();
    } finally {
      setStarting(false);
    }
  };

  const startRun = async () => {
    try {
      const valRes = await bridge.call<{ valid: boolean; problems: string[] }>("plan.validate", {
        phases,
      });
      if (!valRes?.valid) {
        setIsValidated(true);
        setValidationProblems(valRes?.problems ?? []);
        pushToast({
          title: "Cannot start run",
          description: "Fix validation problems before starting the overnight run.",
          tone: "danger",
        });
        return;
      }
      const targetPlan = plan ?? { id: "active_plan", title: "Continuous Delivery Plan" };
      const saved = await bridge.call<{ planId?: string; projectId?: string }>("plan.save", {
        plan: targetPlan,
        phases,
      });
      const resolvedPlan = {
        ...targetPlan,
        id: saved?.planId ?? targetPlan.id,
        project_id: saved?.projectId ?? targetPlan.project_id,
      };
      setPlan(resolvedPlan);
      setBaseline(JSON.stringify(phases));
      setSavedIds(new Set(phases.map((p) => p.id)));
      await bridge.call("engine.start", {
        planId: resolvedPlan.id,
        projectId: resolvedPlan.project_id,
        phases,
      });
      await refreshSnapshot();
      pushToast({
        title: "Overnight run started",
        description: "Follow it live in Mission Control.",
        tone: "success",
      });
    } catch (err) {
      pushToast({
        title: "Could not start run",
        description: String(err),
        tone: "danger",
      });
    }
  };

  const handleSavePlan = async () => {
    try {
      const targetPlan = plan ?? { id: "active_plan", title: "Continuous Delivery Plan" };
      const saved = await bridge.call<{ planId?: string; projectId?: string; retiredInstead?: string[] }>("plan.save", {
        plan: targetPlan,
        phases,
      });
      setPlan((current) => {
        const base = current ?? targetPlan;
        return {
          ...base,
          id: saved?.planId ?? base.id,
          project_id: saved?.projectId ?? base.project_id,
        };
      });
      const retiredInstead = saved?.retiredInstead ?? [];
      if (retiredInstead.length > 0) {
        // Phases that already ran keep their history, so they were retired instead of deleted.
        await loadPlan();
      } else {
        setBaseline(JSON.stringify(phases));
        setSavedIds(new Set(phases.map((p) => p.id)));
      }
      pushToast({
        title: "Plan saved",
        description:
          retiredInstead.length > 0
            ? `${retiredInstead.join(", ")} already ran, so ${retiredInstead.length === 1 ? "it was" : "they were"} retired instead of deleted. History is kept; show retired phases to restore.`
            : "All phases and dependency configurations persisted.",
        tone: "success",
      });
    } catch (err) {
      pushToast({
        title: "Save failed",
        description: String(err),
        tone: "danger",
      });
    }
  };

  const handleImportQueue = async () => {
    try {
      const res = await bridge.call<{ plan: { id: string; title: string; project_id?: string; goal?: string }; phases: PlanPhase[] }>(
        "plan.importQueue",
        { queue: importJson },
      );
      if (res?.phases) {
        setPlan(res.plan);
        setPhases(
          res.phases.map((phase) => ({
            ...phase,
            prompt: phase.prompt ?? "",
            depends_on: phase.depends_on ?? [],
            timeout_minutes: phase.timeout_minutes ?? 90,
            auto_merge: Boolean(phase.auto_merge),
            release_after_merge: Boolean(phase.release_after_merge),
            force_rerun: Boolean(phase.force_rerun),
          })),
        );
        setSelectedPhases(new Set());
        setSelectedId(res.phases[0]?.id ?? null);
        // The import is already saved by the app, so the screen matches the plan again.
        const imported = res.phases.map((phase) => ({
          ...phase,
          prompt: phase.prompt ?? "",
          depends_on: phase.depends_on ?? [],
          timeout_minutes: phase.timeout_minutes ?? 90,
          auto_merge: Boolean(phase.auto_merge),
          release_after_merge: Boolean(phase.release_after_merge),
          force_rerun: Boolean(phase.force_rerun),
        }));
        setBaseline(JSON.stringify(imported));
        setSavedIds(new Set(imported.map((p) => p.id)));
        await refreshSnapshot();
        setShowImportModal(false);
        setImportJson("");
        pushToast({
          title: "Queue imported",
          description: `Imported ${res.phases.length} phase(s) from legacy queue.json.`,
          tone: "success",
        });
      }
    } catch (err) {
      pushToast({
        title: "Import failed",
        description: String(err),
        tone: "danger",
      });
    }
  };

  const handleExportQueue = async () => {
    try {
      const res = await bridge.call<Record<string, unknown>>("plan.exportQueue", {
        planId: plan?.id,
      });
      setExportJson(JSON.stringify(res, null, 2));
      setShowExportModal(true);
    } catch (err) {
      pushToast({
        title: "Export failed",
        description: String(err),
        tone: "danger",
      });
    }
  };

  const targetProject = (() => {
    const id = plan?.project_id ?? activeProjectId ?? null;
    const found = snapshotProjects.find((p) => p.id === id);
    if (found) return `${found.name} (${found.repo})`;
    return id ?? "the active project";
  })();

  const handleAddPhase = () => {
    let nextIdx = phases.length + 1;
    while (phases.some((p) => p.id === `p${nextIdx}`)) {
      nextIdx += 1;
    }
    const newId = `p${nextIdx}`;
    const newPhase: PlanPhase = {
      id: newId,
      title: `Phase ${nextIdx}: New Feature`,
      branch: `feat/${newId}`,
      prompt: "",
      depends_on: phases.length > 0 ? [phases[phases.length - 1].id] : [],
      ladder: "backend",
      timeout_minutes: 90,
      auto_merge: true,
      release_after_merge: false,
      require_codex_review: true,
      implementer: "Antigravity",
    };
    setPhases((prev) => [...prev, newPhase]);
    setAutoFields((prev) => ({ ...prev, [newId]: [...AUTO_FIELDS] }));
    setSelectedId(newId);
    selectTitleNext.current = true;
  };

  // A new phase starts with a placeholder title. Select it when the editor opens so pasting a title replaces
  // the placeholder instead of landing in the middle of it ("Phase 18: N<pasted>ew Feature").
  useEffect(() => {
    if (!selectTitleNext.current) return;
    const input = document.getElementById("phase-title") as HTMLInputElement | null;
    if (input && DEFAULT_PHASE_TITLE.test(input.value)) {
      selectTitleNext.current = false;
      input.focus();
      input.select();
    }
  });

  const handleRetirePhase = async (phase: PlanPhase) => {
    try {
      await bridge.call("plan.retirePhase", { phaseId: phase.id });
      const retiredAt = new Date().toISOString();
      setPhases((prev) => prev.map((p) => (p.id === phase.id ? { ...p, retired_at: retiredAt } : p)));
      // Retiring is saved on the spot, so it is not an unsaved change.
      setBaseline((prev) => {
        try {
          const list = JSON.parse(prev) as PlanPhase[];
          return JSON.stringify(list.map((p) => (p.id === phase.id ? { ...p, retired_at: retiredAt } : p)));
        } catch {
          return prev;
        }
      });
      setSelectedId((current) => (current === phase.id ? null : current));
      pushToast({
        title: `Retired ${phase.id}`,
        description: "Hidden from the list and skipped at Start run. Its history is kept. Use Show retired to restore it.",
        tone: "success",
      });
    } catch (err) {
      pushToast({ title: "Could not retire the phase", description: String(err), tone: "danger" });
    }
  };

  const handleRestorePhase = async (phase: PlanPhase) => {
    try {
      await bridge.call("plan.restorePhase", { phaseId: phase.id });
      const restore = (p: PlanPhase) => (p.id === phase.id ? { ...p, retired_at: null } : p);
      setPhases((prev) => prev.map(restore));
      setBaseline((prev) => {
        try {
          return JSON.stringify((JSON.parse(prev) as PlanPhase[]).map(restore));
        } catch {
          return prev;
        }
      });
      pushToast({ title: `Restored ${phase.id}`, description: "It will be checked again at the next Start run.", tone: "success" });
    } catch (err) {
      pushToast({ title: "Could not restore the phase", description: String(err), tone: "danger" });
    }
  };

  const handleDeletePhase = (id: string) => {
    setPhases((prev) => prev.filter((p) => p.id !== id));
    setSelectedPhases((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
    if (selectedId === id) {
      const remaining = visiblePhases.filter((p) => p.id !== id);
      setSelectedId(remaining[0]?.id ?? null);
    }
    pushToast({
      title: `Removed ${id} from the screen`,
      description: "The plan is not changed until you press Save. To hide a finished phase for good and keep its history, use Retire.",
      tone: "warning",
    });
  };

  const toggleSelectAll = () => {
    if (selectedPhases.size === visiblePhases.length) {
      setSelectedPhases(new Set());
    } else {
      setSelectedPhases(new Set(visiblePhases.map((p) => p.id)));
    }
  };

  const toggleSelectPhase = (id: string) => {
    setSelectedPhases((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const updateBulkImplementer = async (reset: boolean) => {
    const ids = Array.from(selectedPhases);
    try {
      const targetPlan = plan ?? { id: "active_plan", title: "Continuous Delivery Plan" };
      const saved = await bridge.call<{ planId?: string; projectId?: string }>("plan.save", {
        plan: targetPlan,
        phases,
      });
      setPlan((current) => {
        const base = current ?? targetPlan;
        return {
          ...base,
          id: saved?.planId ?? base.id,
          project_id: saved?.projectId ?? base.project_id,
        };
      });
      await bridge.call("plan.setImplementer", reset
        ? { phaseIds: ids, reset: true }
        : { phaseIds: ids, engine: bulkEngine, model: bulkModel, effort: bulkEffort });
      setPhases((prev) => prev.map((p) => ids.includes(p.id)
        ? reset
          ? { ...p, overrideImplementer: undefined, overrideModel: undefined, overrideEffort: undefined }
          : { ...p, overrideImplementer: bulkEngine, overrideModel: bulkModel, overrideEffort: bulkEffort }
        : p));
      pushToast({
        title: reset ? "Reset to plan" : "Implementer overridden",
        description: reset ? "The selected phases use the plan's implementer." : "The selected phases have been assigned.",
        tone: "info",
      });
    } catch (err) {
      pushToast({ title: "Could not update implementer", description: String(err), tone: "danger" });
    }
  };

  return (
    <div className="flex flex-col gap-5">
      <PageHeader
        title="Plan Builder"
        description="Order phases, check dependencies, and choose which AI handles each phase."
        action={
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="secondary"
              icon="Upload"
              onClick={() => setShowImportModal(true)}
            >
              Import queue.json
            </Button>
            <Button
              variant="secondary"
              icon="Download"
              onClick={() => void handleExportQueue()}
            >
              Export
            </Button>
            <Button
              variant="secondary"
              icon="CheckCircle"
              onClick={() => void handleValidate()}
            >
              Validate
            </Button>
            <Button
              variant="secondary"
              icon="Save"
              onClick={() => void handleSavePlan()}
            >
              Save
            </Button>
            {runActive || runPaused ? (
              <div className="flex flex-wrap items-center gap-2" role="status" data-testid="run-in-progress">
                <Badge tone={runPaused ? "warning" : "info"}>
                  <Icon name={runPaused ? "PauseCircle" : "Activity"} size={16} />
                  <span>
                    {runPaused ? "Run paused" : "Run in progress"}
                    {(runningNow?.phaseTitle ?? activePhaseTitle) ? `: ${runningNow?.phaseTitle ?? activePhaseTitle}` : ""}
                  </span>
                </Badge>
                <Button
                  variant="secondary"
                  icon={runPaused ? "Play" : "PauseCircle"}
                  loading={pauseBusy}
                  onClick={() => void handlePauseResume()}
                >
                  {runPaused ? "Resume" : "Pause"}
                </Button>
                <Button variant="primary" icon="Activity" onClick={() => (dirty ? setLeaveConfirm(true) : navigate("/"))}>
                  Open Mission Control
                </Button>
              </div>
            ) : (
              <Button
                variant="primary"
                icon="Play"
                loading={starting}
                disabled={starting}
                onClick={() => setConfirmTarget("start")}
              >
                {starting ? "Starting run" : "Start run"}
              </Button>
            )}
          </div>
        }
      />

      {dirty && (
        <div
          role="status"
          data-testid="unsaved-changes"
          className="ns-glass flex flex-wrap items-center justify-between gap-3 rounded-lg border border-status-warning/50 bg-status-warning/10 p-3"
        >
          <div className="flex items-center gap-2 text-xs font-semibold text-text-primary">
            <Icon name="AlertTriangle" size={16} />
            <span>You have unsaved changes. Edits and deletions here only change this screen until you press Save.</span>
          </div>
          <Button size="sm" variant="primary" icon="Save" onClick={() => void handleSavePlan()}>
            Save now
          </Button>
        </div>
      )}

      {/* Validation results banner */}
      {isValidated && validationProblems && validationProblems.length > 0 && (
        <div
          role="alert"
          className="ns-glass rounded-lg border border-status-danger/40 bg-status-danger/10 p-4"
        >
          <div className="flex items-center gap-2 text-sm font-semibold text-status-danger">
            <Icon name="AlertCircle" size={16} />
            <span>Plan DAG validation findings ({validationProblems.length})</span>
          </div>
          <ul className="mt-2 list-inside list-disc space-y-1 text-xs text-text-primary">
            {validationProblems.map((p, idx) => (
              <li key={idx}>{p}</li>
            ))}
          </ul>
        </div>
      )}

      {isValidated && validationProblems && validationProblems.length === 0 && (
        <div
          role="status"
          className="ns-glass rounded-lg border border-status-success/40 bg-status-success/10 p-3"
        >
          <div className="flex items-center gap-2 text-xs font-semibold text-status-success">
            <Icon name="CheckCircle2" size={16} />
            <span>Plan is valid: DAG is acyclic, branches are verified, and failover ladders are recognized.</span>
          </div>
        </div>
      )}

      {phases.length === 0 && !loading ? (
        <EmptyState
          icon="ListChecks"
          title="No phases loaded yet"
          description="Create a phased plan or import a legacy queue.json file to configure prompts and timeouts."
          actionLabel="Create first phase"
          onAction={handleAddPhase}
        />
      ) : (
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
          {/* Left Column: Phase list */}
          <div className="flex flex-col gap-3 lg:col-span-5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <Checkbox
                  id="select-all-phases"
                  label={`All (${visiblePhases.length})`}
                  checked={
                    selectedPhases.size === visiblePhases.length && visiblePhases.length > 0
                  }
                  onChange={toggleSelectAll}
                />
              </div>
              <div className="flex items-center gap-1">
                {retiredCount > 0 && (
                  <Button
                    size="sm"
                    variant="ghost"
                    icon={showRetired ? "EyeOff" : "Eye"}
                    onClick={() => setShowRetired((v) => !v)}
                  >
                    {showRetired ? "Hide retired" : `Show retired (${retiredCount})`}
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="ghost"
                  icon="Plus"
                  onClick={() => setConfirmTarget("add")}
                >
                  Add phase
                </Button>
              </div>
            </div>

            {/* Bulk action bar */}
            {selectedPhases.size > 0 && (
              <GlassCard className="p-3">
                <div className="flex flex-col gap-2">
                  <span className="text-xs font-medium text-text-secondary">
                    {selectedPhases.size} phase(s) selected
                  </span>
                  <div className="flex flex-wrap items-center gap-2">
                    <Select
                      id="bulk-engine-select"
                      label="Assign AI engine"
                      value={bulkEngine}
                      onChange={(val) => setBulkEngine(val)}
                      options={ENGINE_OPTIONS}
                      className="min-w-36 text-xs"
                    />
                    <TextField
                      id="bulk-model-input"
                      label="Model"
                      value={bulkModel}
                      onChange={(e) => setBulkModel(e.target.value)}
                      placeholder="auto"
                      className="min-w-32 text-xs"
                    />
                    <Select
                      id="bulk-effort-select"
                      label="Effort level"
                      value={bulkEffort}
                      onChange={(val) => setBulkEffort(val)}
                      options={EFFORT_OPTIONS}
                      className="min-w-32 text-xs"
                    />
                    <Button size="sm" variant="secondary" onClick={() => void updateBulkImplementer(false)}>
                      Set implementer
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => void updateBulkImplementer(true)}>
                      Reset to plan
                    </Button>
                  </div>
                </div>
              </GlassCard>
            )}

            {/* Draggable & keyboard-accessible phase list */}
            <div className="flex flex-col gap-2">
              {visiblePhases.map((phase, idx) => {
                const isSelected = selectedId === phase.id;
                const isChecked = selectedPhases.has(phase.id);
                return (
                  <article
                    key={phase.id}
                    draggable
                    onDragStart={() => setDraggedIndex(idx)}
                    onDragOver={(e) => {
                      e.preventDefault();
                    }}
                    onDrop={() => {
                      if (draggedIndex !== null && draggedIndex !== idx) {
                        movePhase(draggedIndex, idx);
                        setDraggedIndex(null);
                      }
                    }}
                    className={`ns-glass flex flex-col gap-2 rounded-lg p-3 transition ${
                      phase.retired_at ? "opacity-60" : ""
                    } ${
                      isSelected
                        ? "border-accent-primary/60 bg-surface-panel/90"
                        : "hover:bg-surface-elevated/60"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <Checkbox
                          id={`check-${phase.id}`}
                          label={`Select ${phase.id}`}
                          checked={isChecked}
                          onChange={() => toggleSelectPhase(phase.id)}
                          className="[&_span.flex-1]:sr-only"
                        />
                        <button
                          type="button"
                          onClick={() => setSelectedId(phase.id)}
                          className="flex items-center gap-2 text-left focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring rounded"
                        >
                          <Badge tone="neutral">{phase.id}</Badge>
                          {phase.retired_at && <Badge tone="warning">Retired</Badge>}
                          <span className="text-xs font-semibold text-text-primary line-clamp-1 hover:text-accent-primary">
                            {phase.title}
                          </span>
                        </button>
                      </div>

                      {/* Reorder buttons */}
                      <div className="flex items-center gap-1">
                        <button
                          type="button"
                          disabled={idx === 0}
                          onClick={() => movePhase(idx, idx - 1)}
                          aria-label={`Move phase ${phase.id} up`}
                          className="rounded p-1 text-text-muted hover:text-text-primary disabled:opacity-30"
                        >
                          <Icon name="ChevronUp" size={16} />
                        </button>
                        <button
                          type="button"
                          disabled={idx === visiblePhases.length - 1}
                          onClick={() => movePhase(idx, idx + 1)}
                          aria-label={`Move phase ${phase.id} down`}
                          className="rounded p-1 text-text-muted hover:text-text-primary disabled:opacity-30"
                        >
                          <Icon name="ChevronDown" size={16} />
                        </button>
                      </div>
                    </div>

                    {/* Chips metadata row */}
                    <div
                      onClick={() => setSelectedId(phase.id)}
                      className="flex cursor-pointer flex-wrap items-center gap-1.5 text-xs text-text-muted"
                    >
                      {phase.depends_on.length > 0 ? (
                        phase.depends_on.map((dep) => (
                          <span
                            key={dep}
                            className="rounded bg-surface-elevated px-1.5 py-0.5 text-xs text-text-secondary"
                          >
                            dep: {dep}
                          </span>
                        ))
                      ) : (
                        <span className="rounded bg-surface-elevated px-1.5 py-0.5 text-xs text-text-muted">
                          root phase
                        </span>
                      )}

                      <span className="rounded bg-surface-elevated px-1.5 py-0.5 text-xs text-accent-primary">
                        ladder: {phase.ladder}
                      </span>

                      <span className="rounded bg-surface-elevated px-1.5 py-0.5 text-xs text-text-secondary">
                        {phase.timeout_minutes}m limit
                      </span>

                      {/* Implementer column */}
                      <div className="ml-auto flex items-center gap-1">
                        <span className="text-xs text-text-secondary">
                          {phase.overrideImplementer || phase.implementer || "Antigravity"}
                        </span>
                        {phase.overrideImplementer && (
                          <Badge tone="warning">Overridden</Badge>
                        )}
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>
          </div>

          {/* Right Column: Selected phase editor */}
          <div className="lg:col-span-7">
            {activePhase ? (
              <GlassCard
                title={`Edit Phase: ${activePhase.id}`}
                icon="FileCode"
                action={
                  <div className="flex items-center gap-1">
                    {activePhase.retired_at ? (
                      <Button size="sm" variant="secondary" icon="RotateCcw" onClick={() => void handleRestorePhase(activePhase)}>
                        Restore
                      </Button>
                    ) : (
                      <Button
                        size="sm"
                        variant="secondary"
                        icon="Archive"
                        disabled={!savedIds.has(activePhase.id)}
                        title={savedIds.has(activePhase.id) ? undefined : "Save the plan first, then this phase can be retired"}
                        onClick={() => setRetireTarget(activePhase)}
                      >
                        Retire
                      </Button>
                    )}
                    <Button
                      size="sm"
                      variant="ghost"
                      icon="Trash2"
                      onClick={() => handleDeletePhase(activePhase.id)}
                    >
                      Delete
                    </Button>
                  </div>
                }
              >
                <div className="flex flex-col gap-4">
                  <CodeEditor
                    id="phase-prompt"
                    label="What should this phase do?"
                    value={activePhase.prompt ?? ""}
                    onChange={handlePromptChange}
                    language="prompt"
                    rows={8}
                    placeholder="Describe the change in plain words. The title, branch, AI ladder, time limit and dependencies fill in from this."
                    helperText="Sent to the AI as .nightshift_prompt.md."
                  />

                  <TextField
                    id="phase-title"
                    label="Title"
                    value={activePhase.title}
                    onChange={(e) => editDetail("title", { title: e.target.value })}
                  />

                  <div
                    className="flex flex-wrap items-center gap-2 rounded-lg border border-border-subtle bg-surface-raised p-3 text-xs text-text-secondary"
                    data-testid="autofill-summary"
                  >
                    <Icon name="Sparkles" size={16} className="text-accent-primary" />
                    <span className="font-medium text-text-primary">
                      {(autoFields[activePhase.id]?.length ?? 0) > 0 ? "Filled from the prompt:" : "Details:"}
                    </span>
                    <Badge tone="neutral">{activePhase.branch}</Badge>
                    <Badge tone="info">ladder: {activePhase.ladder}</Badge>
                    <Badge tone="neutral">{activePhase.timeout_minutes} min limit</Badge>
                    <Badge tone="neutral">
                      {activePhase.depends_on.length > 0 ? `after ${activePhase.depends_on.join(", ")}` : "no dependencies"}
                    </Badge>
                    <Button
                      size="sm"
                      variant="ghost"
                      icon="RefreshCw"
                      className="ml-auto"
                      disabled={!(activePhase.prompt ?? "").trim()}
                      onClick={fillFromPrompt}
                    >
                      Fill from prompt
                    </Button>
                  </div>

                  <details className="group rounded-lg border border-border-subtle p-3" data-testid="phase-details">
                    <summary className="flex cursor-pointer items-center gap-2 text-xs font-medium text-text-secondary rounded-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring">
                      <Icon name="ChevronDown" size={16} className="transition-transform group-open:rotate-180" />
                      <span>Change the details yourself</span>
                    </summary>
                  <div className="mt-3 flex flex-col gap-4">
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <TextField
                      id="phase-branch"
                      label="Git branch"
                      value={activePhase.branch}
                      onChange={(e) => editDetail("branch", { branch: e.target.value })}
                      helperText="Branch will be created under isolated worktree."
                    />
                    <Select
                      id="phase-ladder"
                      label="Failover ladder"
                      value={activePhase.ladder}
                      onChange={(val) => editDetail("ladder", { ladder: val })}
                      options={(() => {
                        const known = new Set(LADDER_OPTIONS.map((o) => o.value));
                        const extras = [...customLadderNames, activePhase.ladder]
                          .filter((name): name is string => Boolean(name) && !known.has(name))
                          .filter((name, idx, arr) => arr.indexOf(name) === idx)
                          .map((name) => ({ value: name, label: name }));
                        return [...LADDER_OPTIONS, ...extras];
                      })()}
                    />
                  </div>

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <TextField
                      id="phase-timeout"
                      label="Timeout (minutes)"
                      type="number"
                      value={String(activePhase.timeout_minutes)}
                      onChange={(e) =>
                        editDetail("timeout_minutes", {
                          timeout_minutes: Number.parseInt(e.target.value, 10) || 60,
                        })
                      }
                      helperText="Process tree is cleanly killed on timeout."
                    />
                    <TextField
                      id="phase-deps"
                      label="Dependencies (comma-separated phase IDs)"
                      value={activePhase.depends_on.join(", ")}
                      onChange={(e) =>
                        editDetail("depends_on", {
                          depends_on: e.target.value
                            .split(",")
                            .map((s) => s.trim())
                            .filter(Boolean),
                        })
                      }
                      helperText="Phase will only run when all parent phases are merged."
                    />
                  </div>
                  </div>
                  </details>

                  <div className="flex flex-col gap-3 rounded-lg bg-surface-elevated/40 p-4">
                    <Toggle
                      id="toggle-automerge"
                      label="Auto-merge to main on green CI"
                      helperText="Merges pull request cleanly when all CI checks pass."
                      checked={activePhase.auto_merge}
                      onChange={(checked) => updateActivePhase({ auto_merge: checked })}
                    />

                    <Toggle
                      id="toggle-release"
                      label="Publish release preview after merge"
                      helperText="Uploads artifact matching glob pattern and tags release."
                      checked={activePhase.release_after_merge}
                      onChange={(checked) =>
                        updateActivePhase({ release_after_merge: checked })
                      }
                    />

                    <Toggle
                      id="toggle-force-rerun"
                      label="Force rerun if already merged"
                      helperText="Redo implementation even if branch was previously merged."
                      checked={Boolean(activePhase.force_rerun)}
                      onChange={(checked) => updateActivePhase({ force_rerun: checked })}
                    />

                    <Toggle
                      id="toggle-codex-review"
                      label="Require independent Codex review"
                      helperText="Merge only when CircleCI is green and Codex reports zero P1 on the exact head."
                      checked={activePhase.require_codex_review ?? true}
                      onChange={(checked) => updateActivePhase({ require_codex_review: checked })}
                    />
                  </div>
                </div>
              </GlassCard>
            ) : (
              <GlassCard title="No phase selected">
                <p className="text-xs text-text-secondary">
                  Select a phase from the list to view and edit its prompt, ladder, and dependencies.
                </p>
              </GlassCard>
            )}
          </div>
        </div>
      )}

      {/* Import queue.json modal overlay */}
      {showImportModal && (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="import-dialog-title"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-sm"
        >
          <div className="ns-glass w-full max-w-xl rounded-xl border border-border-subtle bg-surface-panel p-6 shadow-2xl">
            <h2 id="import-dialog-title" className="font-display text-lg font-semibold text-text-primary">
              Import legacy queue.json
            </h2>
            <p className="mt-1 text-xs text-text-secondary">
              Paste your existing queue.json configuration to import projects, ladders, and phases.
            </p>
            <div className="mt-4">
              <CodeEditor
                id="import-json-editor"
                label="queue.json content"
                value={importJson}
                onChange={setImportJson}
                language="json"
                rows={10}
                placeholder='{ "repo": "owner/repo", "phases": [...] }'
              />
            </div>
            <div className="mt-4 flex justify-end gap-2">
              <Button
                variant="ghost"
                onClick={() => {
                  setShowImportModal(false);
                  setImportJson("");
                }}
              >
                Cancel
              </Button>
              <Button
                variant="primary"
                onClick={() => void handleImportQueue()}
              >
                Import Plan
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* Export queue.json modal overlay */}
      {showExportModal && (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="export-dialog-title"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-sm"
        >
          <div className="ns-glass w-full max-w-xl rounded-xl border border-border-subtle bg-surface-panel p-6 shadow-2xl">
            <h2 id="export-dialog-title" className="font-display text-lg font-semibold text-text-primary">
              Exported queue.json
            </h2>
            <p className="mt-1 text-xs text-text-secondary">
              Configuration compatible with the legacy queue format and CLI runners.
            </p>
            <div className="mt-4">
              <CodeEditor
                id="export-json-editor"
                label="JSON payload"
                value={exportJson}
                onChange={() => {}}
                readOnly
                language="json"
                rows={10}
              />
            </div>
            <div className="mt-4 flex justify-end gap-2">
              <Button
                variant="primary"
                onClick={() => setShowExportModal(false)}
              >
                Done
              </Button>
            </div>
          </div>
        </div>
      )}
      <ConfirmDialog
        open={resumeConfirm}
        title="Save your edits and resume?"
        description="The run continues with the saved plan, and you have unsaved changes."
        consequence="Saving first makes the run use what you see here. Cancel keeps the run paused so you can review."
        confirmLabel="Save and resume"
        cancelLabel="Keep paused"
        onCancel={() => setResumeConfirm(false)}
        onConfirm={() => void saveThenResume()}
      />
      <ConfirmDialog
        open={leaveConfirm}
        title="Leave without saving?"
        description="You have unsaved changes in Plan Builder."
        consequence="Opening Mission Control now throws these edits away. Save first to keep them."
        confirmLabel="Leave without saving"
        confirmVariant="danger"
        cancelLabel="Stay and keep editing"
        onCancel={() => setLeaveConfirm(false)}
        onConfirm={() => {
          setLeaveConfirm(false);
          navigate("/");
        }}
      />
      <ConfirmDialog
        open={retireTarget !== null}
        title={`Retire ${retireTarget?.id ?? "this phase"}?`}
        description={retireTarget ? `${retireTarget.title}` : ""}
        consequence="It is hidden from the list and skipped when you press Start run, so it is no longer re-checked. Its history stays on record, and you can restore it with Show retired."
        confirmLabel="Retire phase"
        confirmVariant="primary"
        cancelLabel="Keep it"
        onCancel={() => setRetireTarget(null)}
        onConfirm={() => {
          const target = retireTarget;
          setRetireTarget(null);
          if (target) void handleRetirePhase(target);
        }}
      />
      <ConfirmDialog
        open={confirmTarget !== null}
        title={confirmTarget === "start" ? "Start run on this project?" : "Add phase to this project?"}
        description={`Target project: ${targetProject}`}
        consequence={
          confirmTarget === "start"
            ? "The overnight run will work in this project's repository and open pull requests there."
            : "The new phase will be added to this project's plan."
        }
        confirmLabel={confirmTarget === "start" ? "Start run" : "Add phase"}
        confirmVariant="primary"
        cancelLabel="Cancel"
        onCancel={() => setConfirmTarget(null)}
        onConfirm={() => {
          const action = confirmTarget;
          setConfirmTarget(null);
          if (action === "start") void handleStartRun();
          else if (action === "add") handleAddPhase();
        }}
      />
    </div>
  );
}
