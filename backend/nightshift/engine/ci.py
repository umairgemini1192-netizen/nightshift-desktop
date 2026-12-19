"""GitHub Actions CI watcher, flaky-test retry, engine rotation, and self-healing fix loop (BLUEPRINT 5d)."""

from __future__ import annotations

import asyncio
import inspect

import logging
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from nightshift.clock import active_time, SleepClock
from nightshift.engine.ci_recovery import (
    DEFAULT_CI_FIX_ROUNDS,
    NO_PROGRESS_ROUNDS,
    FailureClass,
    ProgressTracker,
    classify_failures,
    failure_signature,
)
from nightshift.engine.lesson_prompts import append_lessons, reviewer_standards, task_context
from nightshift.incidents import SafeRecorder
from nightshift.events import Event, EventBus, timed_activity
from nightshift.store import LeaseConflictError
from nightshift.engine.pipeline_contracts import canonical_contract_json, provider_for_engine
from nightshift.engine.pipeline_economics import PipelineEconomics
from nightshift.engine.pipeline_review import (
    ValidatedReviewResult,
    build_isolated_review_prompt,
    changed_file_line_counts,
    classify_task_risk,
    parse_and_validate_review_output,
    select_independent_reviewer,
    tier_for_engine,
)
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.ui_evidence import (
    PR_BODY_FILE,
    EvidenceOutcome,
    LookVerdict,
    keep_ui_review_block,
    look_review_prompt,
    parse_look_verdict,
    recover_ui_evidence,
)
from nightshift.engine.vcs import GitGhClient
from nightshift.engine.verify import RiskAssessment, check_diff_guards
from nightshift.quota.usage import parse_cli_usage
from nightshift.runners.base import Runner, RunnerResult
from nightshift.store import Store

logger = logging.getLogger(__name__)


_ROUTINE_ROUTE_REJECTIONS = ("not in allowed ladder", "is disabled by owner", "excluded for this step")


def _actionable_route_reasons(reason: str) -> str:
    """The engine rejections in a blocked route the owner can act on (a budget, a login, a cooldown).

    Routine entries such as "not in allowed ladder" are left out so the parked card names the real blocker.
    """
    inner = reason[reason.find("(") + 1: reason.rfind(")")] if "(" in reason and reason.endswith(")") else ""
    entries = [e.strip() for e in inner.split(";") if e.strip()]
    useful = [e for e in entries if not any(r in e for r in _ROUTINE_ROUTE_REJECTIONS)]
    return "; ".join(useful)


@dataclass(frozen=True)
class ReviewFinding:
    priority: str  # "P1" or "P2"
    message: str
    file_path: str | None = None
    line: int | None = None
    kind: str = "defect"
    acceptance_criteria_id: str | None = None


@dataclass(frozen=True)
class CiWatchResult:
    passed: bool
    flaky: bool = False
    rounds_used: int = 0
    detail: str = ""
    last_engine: str = ""
    review_findings: list[ReviewFinding] = field(default_factory=list)
    checked_sha: str | None = None
    expected_base_sha: str | None = None
    ci_jobs: list[Any] = field(default_factory=list)
    reviewer_engine: str = ""
    reviewer_provider: str = ""
    reviewer_tier: str = ""
    contributing_engines: list[str] = field(default_factory=list)
    effective_risk_class: str = ""
    block_reason: str = ""
    review_result: ValidatedReviewResult | None = None
    next_step: str = ""


@dataclass(frozen=True)
class CiObservation:
    """One live, display-only CI reading for an exact repo and PR head. It is never merge-gate evidence.

    ``job`` is blank for a whole-watch state. ``status`` is the provider's job status, or "unavailable"
    (the provider could not be read) or "head_changed" (the PR head moved while watching).
    """

    head_sha: str
    status: str
    job: str = ""
    observed_sha: str = ""
    provider: str = ""
    details_url: str = ""
    build_id: str = ""
    note: str = ""


def _accepts_on_poll(fn: Callable[..., Any]) -> bool:
    """True when a watcher can take ``on_poll`` (older or test watchers with fixed signatures are left alone)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "on_poll" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def observe_ci_checks(vcs: Any, repo: str, branch: str, head_sha: str) -> list[CiObservation]:
    """Read the checks for ``head_sha`` once, through the watcher's own VCS adapter, for display only.

    Uses the cheap status lookup (no artifact listing or per-job provider calls), because this runs on every
    watch poll. ``get_commit_ci_checks`` stays the authoritative read, used once after the checks go green.
    """
    reader = getattr(vcs, "get_commit_ci_status", None) or vcs.get_commit_ci_checks
    try:
        checks = reader(repo, head_sha, branch=branch)
    except Exception as exc:  # noqa: BLE001 - an unreadable provider is an observation, not a CI failure
        return [CiObservation(head_sha=head_sha, status="unavailable", note=f"Could not read CI results: {type(exc).__name__}")]
    if not checks:
        return [CiObservation(head_sha=head_sha, status="unavailable", note="No CI results reported for this commit yet.")]
    return [
        CiObservation(
            head_sha=head_sha,
            job=str(c.name),
            status=str(c.status or "unknown").lower(),
            # A result for any other commit is kept as such so the card can flag it, never merged in.
            observed_sha=str(c.commit_sha or ""),
            provider=str(getattr(c, "provider", "") or ""),
            details_url=str(getattr(c, "details_url", "") or ""),
            build_id=str(c.build_id or ""),
        )
        for c in checks
    ]


def _first_error(log: str) -> str:
    """The first line of a log that names a failure, for a one-line summary."""
    for line in (log or "").splitlines():
        stripped = line.strip()
        if stripped and any(k in stripped for k in ("FAILED", "Error", "error:", "Exception", "AssertionError")):
            return stripped[:200]
    return (log or "").strip().splitlines()[0][:200] if (log or "").strip() else "no log"


def parse_review_findings(text: str) -> list[ReviewFinding]:
    """Parse P1 and P2 findings from independent AI reviewer output."""
    findings: list[ReviewFinding] = []
    lines = text.splitlines()

    for line in lines:
        stripped = line.strip()
        # Match P1 patterns
        if re.search(r"\b(?:P1|PRIORITY[ -]?1|BLOCKING|CRITICAL|BUG|SECURITY)\b", stripped, re.IGNORECASE):
            findings.append(ReviewFinding(priority="P1", message=stripped))
        elif re.search(r"\b(?:P2|PRIORITY[ -]?2|NIT|SUGGESTION|INFO)\b", stripped, re.IGNORECASE):
            findings.append(ReviewFinding(priority="P2", message=stripped))

    return findings


class CiPipelineManager:
    """Manages CI watching, flaky detection, auto-fix rounds, engine rotation, and risk-based review."""

    # Why the last reviewer route found no engine, in words the owner can act on (empty when one was found).
    last_reviewer_block: str = ""

    def __init__(
        self,
        vcs: GitGhClient,
        store: Store,
        scheduler: Scheduler,
        runners: dict[str, Runner],
        runner_resolver: Callable[[str], Runner | None] | None = None,
        event_bus: EventBus | None = None,
        evidence_ops: Any | None = None,
    ) -> None:
        self.vcs = vcs
        # Reads PR checks, publishes screenshot evidence and re-runs the UI contract job. None keeps the
        # older behaviour (no failure classification, no evidence step), as in tests with a fake VCS.
        self.evidence_ops = evidence_ops
        self.store = store
        self.events = event_bus if event_bus is not None else EventBus(store)
        self.scheduler = scheduler
        self.runners = runners
        # Lazily constructs a configured engine's runner (the engine only instantiates the
        # implementer it picked), so availability reflects configuration, not history.
        self.runner_resolver = runner_resolver
        self.economics = PipelineEconomics(store)
        if self.scheduler.router is not None and runners:
            self.scheduler.router.register_runners(runners)

    def push_fixer_work(
        self,
        worktree_dir: Path,
        branch: str,
        label: str,
        *,
        before_push: Callable[[], None] | None = None,
    ) -> bool:
        """Commit and push a fixer's work, since a fixer without GitHub access only commits locally."""
        try:
            if before_push is not None:
                before_push()
            self.vcs.create_checkpoint_commit_and_push(worktree_dir, branch, f"nightshift: {label}")
            return True
        except LeaseConflictError:
            raise
        except Exception as exc:  # a failed push (e.g. flaky network) must not abort the heal loop
            logger.warning("Could not push %s: %s", label, exc)
            return False

    def _runner_for(self, engine: str) -> Runner | None:
        """The runner for an engine, loading it on demand when this run never started it."""
        runner = self.runners.get(engine) or self.runners.get(engine.split("-")[0])
        if runner is None and self.runner_resolver is not None:
            try:
                runner = self.runner_resolver(engine)
            except Exception:
                runner = None
            if runner is not None:
                self.runners[engine] = runner
        return runner

    def _reviewer_blockers(self, route_reason: str, excluded_providers: set[str]) -> str:
        """Why no independent reviewer was found, naming blockers the owner can act on.

        Engines that are unavailable (a budget, a login, a cooldown) are never loaded as runners, so the route
        only says "not in allowed ladder" for them. Their own availability reasons are collected here too.
        """
        found = [r for r in _actionable_route_reasons(route_reason).split("; ") if r]
        router = self.scheduler.router
        for eng in self.store.list_engines():
            eng_id = str(eng.get("id") or "")
            if not eng_id or not int(eng.get("enabled") or 0):
                continue
            if provider_for_engine(eng_id) in excluded_providers:
                continue
            try:
                ok, why = router.check_availability(eng) if router is not None else (True, "")
            except Exception:
                continue
            entry = f"{eng_id}: {why}"
            if not ok and why and not any(r in why for r in _ROUTINE_ROUTE_REJECTIONS) and entry not in found:
                found.append(entry)
        return "; ".join(found)

    def _load_reviewer_candidates(self, excluded_providers: set[str]) -> None:
        """Load runners for usable independent engines this run never started.

        A run that resumes an open PR skips coding, so the runner map can be empty when the review or
        look review needs another provider. Only engines that are enabled and available are loaded.
        """
        if self.runner_resolver is None:
            return
        try:
            engines = self.store.list_engines()
        except Exception:
            return
        for row in engines:
            engine_id = str(row.get("id") or "")
            if not engine_id or not row.get("enabled", 1):
                continue
            if provider_for_engine(engine_id) in excluded_providers:
                continue
            if self.runners.get(engine_id) is not None:
                continue
            try:
                available = self.scheduler.is_engine_available(engine_id)
            except Exception:
                available = False
            if available:
                self._runner_for(engine_id)

    def sync_pr_body(self, repo: str, pr_number: int, worktree_dir: Path) -> None:
        """Use the agent's ``.nightshift/pr_body.md`` as the PR description, keeping any ui-review block."""
        if self.evidence_ops is None:
            return
        body_file = worktree_dir / PR_BODY_FILE
        try:
            new_body = body_file.read_text(encoding="utf-8").strip() if body_file.is_file() else ""
            if not new_body:
                return
            old_body = self.evidence_ops.get_pr_body(repo, pr_number)
            if old_body is None:
                return
            merged = keep_ui_review_block(old_body, new_body)
            if merged.strip() != old_body.replace("\r\n", "\n").strip():
                self.evidence_ops.update_pr_body(repo, pr_number, merged)
        except Exception as exc:  # the description is a nicety; never stop the heal loop for it
            logger.warning("Could not update the PR description from %s: %s", body_file, exc)

    async def recover_evidence(
        self,
        *,
        repo: str,
        local_repo: Path,
        worktree_dir: Path,
        pr_number: int,
        phase_id: str,
        phase_title: str,
        branch: str,
        head: str,
        task_id: str | None,
        failure: FailureClass,
        active_engine: str,
        contributing_providers: set[str],
        risk_class: str,
    ) -> EvidenceOutcome:
        """Run the evidence step for ``head`` (see ``ui_evidence``)."""
        checks = self.vcs.get_commit_ci_checks(repo, head, branch=branch)
        artifacts = [a for c in checks if c.status == "success" for a in (c.artifacts or [])]
        changed = self.vcs.list_changed_files(worktree_dir)

        async def look_reviewer(folder: Path, screen: str) -> LookVerdict:
            if not self.scheduler.has_run_budget_remaining():
                return LookVerdict(
                    approved=False,
                    error="Runaway protection: the run reached its maximum AI calls before the look review "
                    "(raise Max AI calls per run in Settings, or resume in a new run).",
                )
            engine, runner = self.select_reviewer(
                active_engine, contributing_providers=contributing_providers, risk_class=risk_class, task_id=task_id
            )
            if not engine or runner is None:
                return LookVerdict(approved=False, error="No independent reviewer engine is available.")
            self.scheduler.record_invocation()
            timeout = self.scheduler.invocation_timeout_seconds(phase_id, engine, 900)
            res = await runner.run(look_review_prompt(phase_title, changed, screen), folder,
                                   effort="medium", timeout_seconds=timeout)
            await asyncio.sleep(0)
            return parse_look_verdict(f"{res.stdout}\n{res.stderr}", engine)

        try:
            return await recover_ui_evidence(
                ops=self.evidence_ops,
                store=self.store,
                repo=repo,
                local_repo=local_repo,
                pr_number=pr_number,
                phase_id=phase_id,
                phase_title=phase_title,
                head=head,
                task_id=task_id,
                changed_files=changed,
                producer_artifacts=artifacts,
                evidence_links=[c.link for c in failure.evidence],
                look_reviewer=look_reviewer,
            )
        except Exception as exc:
            logger.exception("Evidence step failed")
            return EvidenceOutcome("park", f"The evidence step failed: {exc}", block_reason="evidence_step_failed",
                                   next_step="Resume to try the evidence step again")

    def save_stall_lesson(
        self, phase_id: str, phase_title: str, signature: str, failed_log: str, engines: list[str]
    ) -> str:
        """Remember a failure that several fix rounds and engines could not fix, for later prompts."""
        lesson_id = f"ci-stall-{phase_id}-{signature}"
        try:
            from nightshift.incidents import sanitize_excerpt
            from nightshift.lessons import LessonsLibrary

            tried = ", ".join(engines) or "the fixers"
            LessonsLibrary(self.store).upsert(
                id=lesson_id,
                kind="lesson",
                # The prompt text is fixed wording from NightShift. The failing log line is untrusted data: it is
                # kept in ``replay`` (never rendered into prompts), not in the text.
                text=(
                    f"CI fixes for '{phase_title}' stalled on the same failure; "
                    f"{tried} could not fix it by changing code. Read the failing test and the code under test "
                    "together before editing: the test setup or the plan itself may be wrong."
                )[:600],
                tags={"stage": ["ci_fix"]},
                replay={"phase": phase_id, "signature": signature,
                        "untrusted_excerpt": sanitize_excerpt(_first_error(failed_log))},
            )
        except Exception as exc:
            logger.warning("Could not save the stall lesson %s: %s", lesson_id, exc)
        return lesson_id

    def select_reviewer(
        self,
        implementer_engine: str,
        *,
        contributing_providers: set[str] | None = None,
        risk_class: str = "business_logic",
        graduated_economy_engines: set[str] | None = None,
        task_id: str | None = None,
    ) -> tuple[str, Runner] | tuple[None, None]:
        """Select an independent cross-provider reviewer (AGENT_PIPELINE §§2, 6.1, 6.2, 9.2).

        Enforces all pipeline routing safeguards (free_only_mode, hard budgets,
        high_risk/governance strong-tier rule, Economy benchmark graduation, and
        provider independence). NEVER falls back to self-review.
        """
        excluded = {provider_for_engine(p) for p in (contributing_providers or set()) if p}
        if implementer_engine:
            imp_prov = provider_for_engine(implementer_engine)
            if imp_prov:
                excluded.add(imp_prov)

        self._load_reviewer_candidates(excluded)

        self.last_reviewer_block = ""
        if self.scheduler.router is not None and self.runners:
            route = self.scheduler.router.route_pipeline_task(
                role="reviewer",
                risk_class=risk_class,
                contributing_providers=excluded,
                task_id=task_id,
                allowed_engines=set(self.runners.keys()),
            )
            if route.blocked or not route.chosen_id:
                self.last_reviewer_block = self._reviewer_blockers(route.reason, excluded)
                return None, None
            runner = (
                self.runners.get(route.chosen_id)
                or self.runners.get(route.runner)
                or self.runners.get(route.chosen_id.split("-")[0])
            )
            if runner is None:
                return None, None
            chosen_name = route.runner if route.runner in self.runners else route.chosen_id
            return chosen_name, runner

        engine_tiers = {
            str(e.get("id") or ""): str(e.get("cost_tier") or "")
            for e in self.store.list_engines()
            if e.get("id")
        }
        chosen, runner, _reason = select_independent_reviewer(
            contributing_providers=excluded,
            risk_class=risk_class,
            runners=self.runners,
            is_available=self.scheduler.is_engine_available,
            engine_tiers=engine_tiers,
            graduated_economy_engines=graduated_economy_engines,
        )
        if chosen and runner:
            return chosen, runner
        # No runner loaded (for example after a restart that resumed an open PR): still name the blocker.
        self.last_reviewer_block = self._reviewer_blockers("", excluded)
        return None, None

    def select_required_codex_reviewer(
        self,
        *,
        contributing_providers: set[str] | None = None,
        risk_class: str = "business_logic",
        task_id: str | None = None,
    ) -> tuple[str | None, Runner | None, str]:
        """Select Codex as the required reviewer, enforcing every routing safeguard.

        Returns (engine, runner, "") when Codex may review, else (None, None, reason).
        Never invokes an ineligible (disabled, cooling down, over budget, logged out) engine.
        """
        excluded = {provider_for_engine(p) for p in (contributing_providers or set()) if p}
        if "openai" in excluded:
            return None, None, "Codex (openai) contributed to this branch, so it cannot review it independently"
        chosen = "codex"
        if self.scheduler.router is not None:
            route = self.scheduler.router.route_pipeline_task(
                role="reviewer",
                risk_class=risk_class,
                contributing_providers=excluded,
                task_id=task_id,
                allowed_engines={"codex"},
            )
            if route.blocked or not route.chosen_id:
                why = route.reason or "blocked by routing safeguards"
                return None, None, f"Codex is not eligible to review: {why}"
            chosen = route.chosen_id
        elif not self.scheduler.is_engine_available("codex"):
            return None, None, "Codex is unavailable (disabled, cooling down, over budget or logged out)"
        runner = self.runners.get(chosen) or self.runners.get("codex")
        if runner is None and self.runner_resolver is not None:
            try:
                runner = self.runner_resolver(chosen)
            except Exception:
                runner = None
            if runner is not None:
                self.runners[chosen] = runner
        if runner is None:
            return None, None, "Codex is configured but its runner could not be created"
        return chosen, runner, ""

    async def _run_review_fix_round(
        self,
        *,
        worktree_dir: Path,
        phase_id: str,
        branch: str,
        guardrail_header: str,
        findings_text: str,
        reviewer_label: str,
        changed_files: list[str],
        round_num: int,
        review_round_num: int | None = None,
        active_engine: str,
        task_id_val: str | None,
        effective_risk_class: str,
        allowed_runner_ids: set[str] | None,
        contributing_engines: list[str],
        all_contributing_providers: set[str],
        review_findings: list[ReviewFinding],
        on_status_change: Callable[[str], None] | None,
        before_push: Callable[[], None] | None,
        checked_sha: str = "",
    ) -> tuple[str, CiWatchResult | None]:
        """Run a single review-fix invocation, push the result, and return ``(active_engine, error_result)``."""
        if on_status_change:
            on_status_change("FIXING_REVIEW_P1")
        fix_review_prompt = (
            f"{guardrail_header}\n\nIndependent reviewer ({reviewer_label}) found blocking [P1] issues:\n"
            f"{findings_text}\n\nFix all P1 issues, commit, and push to `{branch}` "
            "(if GitHub is unreachable, commit locally; Night-Shift pushes)."
        )
        prompt_path = worktree_dir / ".nightshift_prompt.md"
        fix_review_prompt = append_lessons(
            fix_review_prompt, store=self.store, events=self.events, phase_id=phase_id,
            task_id=task_id_val, stage="review_fix",
            context=lambda: task_context(self.store, phase_id, changed_files, "review_p1"),
        )
        prompt_path.write_text(fix_review_prompt, encoding="utf-8")

        if not self.scheduler.has_run_budget_remaining():
            return active_engine, CiWatchResult(
                passed=False,
                rounds_used=round_num,
                detail="Runaway protection: max AI invocations per run reached during review fix.",
                last_engine=active_engine,
                review_findings=review_findings,
                contributing_engines=list(contributing_engines),
                effective_risk_class=effective_risk_class,
                block_reason="budget_exhausted",
            )
        choice = self.scheduler.select_engine(
            phase_id=phase_id,
            step_kind="fix_ci",
            current_engine=active_engine,
            task_id=task_id_val,
            risk_class=effective_risk_class,
            role="review_fixer",
            allowed_engines=allowed_runner_ids,
            enforce_pipeline_safeguards=True,
        )
        if not choice:
            return active_engine, CiWatchResult(
                passed=False,
                rounds_used=round_num,
                detail="No engine available for review fix.",
                last_engine=active_engine,
                review_findings=review_findings,
                contributing_engines=list(contributing_engines),
                effective_risk_class=effective_risk_class,
                block_reason="no_fixer_available",
            )
        active_engine = choice.engine
        runner_obj = self._runner_for(active_engine)
        if not runner_obj:
            return active_engine, CiWatchResult(
                passed=False,
                rounds_used=round_num,
                detail=f"Selected review fixer {active_engine} is unavailable.",
                last_engine=active_engine,
                review_findings=review_findings,
                contributing_engines=list(contributing_engines),
                effective_risk_class=effective_risk_class,
                block_reason="no_fixer_available",
            )
        self.scheduler.record_invocation()
        if task_id_val:
            self.store.increment_task_counter(task_id_val, "review_fix_rounds")
        self.scheduler.quota_ledger.record_usage(active_engine, choice.model, event="dispatch")
        timeout = self.scheduler.invocation_timeout_seconds(phase_id, active_engine, 1800)
        if active_engine not in contributing_engines:
            contributing_engines.append(active_engine)
        fix_prov = provider_for_engine(active_engine)
        if fix_prov:
            all_contributing_providers.add(fix_prov)
        fix_t0 = active_time()
        head_before = self.vcs.local_head_sha(worktree_dir) or ""
        fix_res = await runner_obj.run(
            fix_review_prompt, worktree_dir, model=choice.model or None, effort=choice.effort, timeout_seconds=timeout
        )
        await asyncio.sleep(0)
        if task_id_val:
            fix_raw_out = fix_res.stdout if fix_res.rc == 0 else fix_res.stderr
            fix_tin, fix_tout = parse_cli_usage(fix_raw_out or "")
            self.economics.record_ledger_event(
                task_id=task_id_val,
                role="fixer",
                engine_id=active_engine,
                model=choice.model or active_engine,
                risk_class=effective_risk_class,
                tokens_in=fix_tin or (len(fix_review_prompt) // 4),
                tokens_out=fix_tout or (len(fix_raw_out or "") // 4),
                wall_seconds=round(active_time() - fix_t0, 3),
                outcome="ok" if fix_res.rc == 0 else "retry",
            )
        fix_label = review_round_num if review_round_num is not None else round_num + 1
        push_res = self.push_fixer_work(
            worktree_dir, branch, f"review fix round {fix_label}", before_push=before_push
        )
        pushed = bool(push_res[0]) if isinstance(push_res, tuple) else (True if push_res is None else bool(push_res))
        if not pushed:
            blocked_commit = checked_sha or head_before
            return active_engine, CiWatchResult(
                passed=False,
                rounds_used=round_num,
                detail=f"Unresolved P1 review findings (review fix round {fix_label} push failed): {findings_text}",
                last_engine=active_engine,
                review_findings=review_findings,
                checked_sha=blocked_commit,
                contributing_engines=list(contributing_engines),
                effective_risk_class=effective_risk_class,
                block_reason="unresolved_p1_findings",
            )
        return active_engine, None

    async def watch_and_heal(
        self,
        repo: str,
        local_repo: Path,
        worktree_dir: Path,
        phase_id: str,
        phase_title: str,
        branch: str,
        pr_number: int,
        initial_engine: str,
        risk: RiskAssessment,
        *,
        max_retries: int = DEFAULT_CI_FIX_ROUNDS,
        guardrail_header: str = "",
        on_status_change: Callable[[str], None] | None = None,
        task_contract: dict[str, Any] | None = None,
        contributing_providers: set[str] | None = None,
        risk_class: str | None = None,
        critical_paths: list[str] | None = None,
        max_review_fix_rounds: int = 4,
        require_independent_reviewer: bool = True,
        require_codex_review: bool | None = None,
        no_progress_rounds: int = NO_PROGRESS_ROUNDS,
        on_ci_observation: Callable[[list[CiObservation]], None] | None = None,
        before_push: Callable[[], None] | None = None,
        prior_review_findings: str | None = None,
        prior_review_blocked_sha: str | None = None,
    ) -> CiWatchResult:
        """Watch CI checks and auto-fix failures up to max_retries with engine rotation.

        ``on_ci_observation`` receives display-only readings of the exact PR head from inside the one CI
        wait (every poll, through ``watch_pr_checks(on_poll=...)``), so queued, running and failed checks reach
        the app while the watch is live and even when the phase later parks. A moved head ends the wait.

        Fix rounds that end on the same failure ``no_progress_rounds`` times in a row switch to another
        engine once; if that engine stalls the same way, the phase parks with a saved lesson.
        """
        def publish(head: str, observations: list[CiObservation] | None = None) -> None:
            # Display-only: a failure here must never change the CI result or the merge gates.
            if on_ci_observation is None or not head:
                return
            try:
                on_ci_observation(observations if observations is not None else observe_ci_checks(self.vcs, repo, branch, head))
            except Exception:  # noqa: BLE001
                pass

        def watch_checks(head: str) -> tuple[bool, str, str]:
            """The one CI wait. Readings are published from inside it, so there is no second polling loop.

            Returns (passed, message, moved_to) where ``moved_to`` is the new head when the pull request head
            moved during the wait (the wait then ends early), or "".
            """
            moved = {"sha": ""}

            def on_poll() -> bool:
                try:
                    snap = self.vcs.find_open_pr(repo, branch)
                    current = str((snap or {}).get("headRefOid") or "")
                except Exception:  # noqa: BLE001 - an unreadable head is retried on the next reading
                    current = ""
                if current and current != head:
                    moved["sha"] = current
                    publish(head, [CiObservation(
                        head_sha=head, status="head_changed", observed_sha=current,
                        note="The pull request head changed while CI was running.",
                    )])
                    return False
                publish(head)
                return True

            watch = self.vcs.watch_pr_checks
            if on_ci_observation is not None and _accepts_on_poll(watch):
                ok, msg = watch(repo, pr_number, worktree_dir, on_poll=on_poll)
            else:
                # This watcher reports no readings while it waits, so publish what it left behind.
                publish(head)
                ok, msg = watch(repo, pr_number, worktree_dir)
                publish(head)
            return ok, msg, moved["sha"]

        active_engine = initial_engine
        engine_failure_count = 0
        flaky_detected = False
        effective_max_review_fix_rounds = max_review_fix_rounds
        review_fix_rounds_used = 0
        contributing_engines: list[str] = []
        all_contributing_providers: set[str] = {
            provider_for_engine(p) for p in (contributing_providers or set()) if p
        }
        if initial_engine and initial_engine not in ("unknown", "none"):
            init_prov = provider_for_engine(initial_engine)
            if init_prov:
                all_contributing_providers.add(init_prov)

        task_id_val = str(task_contract.get("task_id") or "") or None if task_contract is not None else None
        if task_contract is not None:
            try:
                contract_budget = json.loads(str(task_contract.get("budget_json") or "{}"))
            except Exception:
                contract_budget = {}
            if isinstance(contract_budget, dict):
                contract_max_rev_fix = int(contract_budget.get("max_review_fix_rounds", 4))
                effective_max_review_fix_rounds = min(effective_max_review_fix_rounds, contract_max_rev_fix)
        if task_id_val:
            persisted_task = self.store.get_task(task_id_val)
            if persisted_task is not None:
                review_fix_rounds_used = int(persisted_task.get("review_fix_rounds") or 0)
        pending_findings_text = (prior_review_findings or "").strip()
        pending_blocked_sha = (prior_review_blocked_sha or "").strip()
        if not pending_findings_text and task_id_val:
            raw_pending = self.store.get_setting(f"task.pending_review_findings.{task_id_val}", "") or ""
            if raw_pending:
                try:
                    parsed_pending = json.loads(raw_pending)
                    if isinstance(parsed_pending, dict):
                        pending_findings_text = str(parsed_pending.get("findings") or "").strip()
                        if not pending_blocked_sha:
                            pending_blocked_sha = str(parsed_pending.get("blocked_sha") or "").strip()
                    else:
                        pending_findings_text = raw_pending.strip()
                except Exception:
                    pending_findings_text = raw_pending.strip()
        base_risk_for_routing = str(risk_class or (task_contract or {}).get("risk_class") or "business_logic")
        allowed_runner_ids = set(self.runners.keys()) if self.runners else None
        progress = ProgressTracker(no_progress_rounds) if no_progress_rounds else None
        rotated_for_stall = False
        evidence_attempts: dict[str, int] = {}
        look_feedback = ""
        self.sync_pr_body(repo, pr_number, worktree_dir)

        ci_fix_rounds_used = 0
        remaining_review_rounds = max(0, effective_max_review_fix_rounds - review_fix_rounds_used)
        max_watch_iterations = max_retries + remaining_review_rounds + 1
        for _watch_iter in range(max_watch_iterations):
            if on_status_change:
                on_status_change(f"WATCHING_CI ({ci_fix_rounds_used + 1}/{max_retries + 1})")

            failure: FailureClass | None = None
            while True:
                # Bind the check and review to a stable PR head and base branch SHA.
                expected_base_sha = self.vcs.remote_branch_sha(local_repo, "main")
                snapshot = self.vcs.find_open_pr(repo, branch)
                checked_sha = str(snapshot.get("headRefOid") or "") if snapshot else ""
                if not checked_sha or self.vcs.local_head_sha(worktree_dir) != checked_sha:
                    publish(checked_sha, [CiObservation(
                        head_sha=checked_sha, status="head_changed", observed_sha=self.vcs.local_head_sha(worktree_dir) or "",
                        note="The local checkout does not match the pull request head.",
                    )])
                    return CiWatchResult(passed=False, detail="Local checkout does not match the PR head.", last_engine=active_engine)
                wake_clock = SleepClock()
                with timed_activity(self.events, "ci_wait", phase_id=phase_id, task_id=task_id_val, engine=active_engine):
                    passed, ci_msg, moved_to = watch_checks(checked_sha)
                await asyncio.sleep(0)
                if moved_to:
                    return CiWatchResult(passed=False, detail="PR head changed while CI was running.", last_engine=active_engine)
                if wake_clock.jumped() and self.scheduler.login_checker is not None:
                    self.scheduler.login_checker.check_all(repo=repo, force=True)

                # 1. Flaky test detector: if failed, re-run checks once before burning a fix round
                if not passed and ci_fix_rounds_used == 0 and not evidence_attempts:
                    with timed_activity(self.events, "ci_wait", phase_id=phase_id, task_id=task_id_val, engine=active_engine):
                        rerun_passed, rerun_msg, rerun_moved = watch_checks(checked_sha)
                    await asyncio.sleep(0)
                    if rerun_moved:
                        return CiWatchResult(passed=False, detail="PR head changed while CI was running.", last_engine=active_engine)
                    if rerun_passed:
                        flaky_detected = True
                        passed = True
                        ci_msg = "Passed on re-run without code change (flaky test)"

                failure = None
                if passed or self.evidence_ops is None:
                    break
                # 2. Read the failure. Only the UI contract failing means evidence is missing, not code:
                # the evidence step handles it and no fix round is used.
                failure = classify_failures(self.evidence_ops.list_pr_checks(repo, pr_number))
                if failure.kind != "evidence_only":
                    break
                tries = evidence_attempts.get(checked_sha, 0)
                if tries >= 2:
                    return CiWatchResult(
                        passed=False,
                        rounds_used=ci_fix_rounds_used,
                        detail="The UI contract still fails after Night-Shift added screenshot evidence twice for "
                        f"{checked_sha[:7]}. Last check output: {ci_msg[-300:]}",
                        last_engine=active_engine,
                        checked_sha=checked_sha,
                        contributing_engines=list(contributing_engines),
                        block_reason="evidence_rejected",
                        next_step="Read the UI contract job output and fix the ui-review block",
                    )
                evidence_attempts[checked_sha] = tries + 1
                if on_status_change:
                    on_status_change("ADDING_UI_EVIDENCE")
                outcome = await self.recover_evidence(
                    repo=repo, local_repo=local_repo, worktree_dir=worktree_dir, pr_number=pr_number,
                    phase_id=phase_id, phase_title=phase_title, branch=branch, head=checked_sha,
                    task_id=task_id_val, failure=failure, active_engine=active_engine,
                    contributing_providers=all_contributing_providers, risk_class=base_risk_for_routing,
                )
                self.events.emit(Event(kind="ci.evidence", phase_id=phase_id, plain_text=outcome.detail,
                                       payload={"outcome": outcome.kind, "head": checked_sha}))
                if outcome.kind == "retry":
                    continue
                if outcome.kind == "fix":
                    look_feedback = outcome.feedback
                    break
                return CiWatchResult(
                    passed=False,
                    rounds_used=ci_fix_rounds_used,
                    detail=outcome.detail,
                    last_engine=active_engine,
                    checked_sha=checked_sha,
                    contributing_engines=list(contributing_engines),
                    block_reason=outcome.block_reason,
                    next_step=outcome.next_step,
                )

            if passed:
                # CI is green! Now run Risk-based independent review (AGENT_PIPELINE §§6.1, 9.2)
                review_findings: list[ReviewFinding] = []
                verified_reviewer_engine = ""
                verified_reviewer_provider = ""
                verified_reviewer_tier = ""
                validated_review: ValidatedReviewResult | None = None
                pending_findings_approved = False
                effective_risk_class = str(risk_class or (task_contract or {}).get("risk_class") or "business_logic")

                diff_text = self.vcs.get_diff(worktree_dir)
                changed_files = self.vcs.list_changed_files(worktree_dir)
                diff_entries = self.vcs.list_changed_entries(worktree_dir)
                test_snapshots = self.vcs.get_test_file_snapshots(worktree_dir, diff_entries)
                contract_allowed_globs = (
                    json.loads(str(task_contract.get("allowed_globs_json") or "[]"))
                    if task_contract is not None
                    else None
                )
                contract_forbidden_globs = (
                    json.loads(str(task_contract.get("forbidden_globs_json") or "[]"))
                    if task_contract is not None
                    else None
                )
                guard_findings = check_diff_guards(
                    worktree_dir,
                    changed_files,
                    diff_text,
                    diff_entries=diff_entries,
                    allowed_globs=contract_allowed_globs,
                    forbidden_globs=contract_forbidden_globs,
                    test_file_snapshots=test_snapshots,
                )
                non_split_findings = [f for f in guard_findings if f.guard != "governance_split_required"]
                if non_split_findings:
                    for finding in non_split_findings:
                        self.store.record_guard_result(phase_id, finding.guard, passed=False, detail=finding.message)
                    return CiWatchResult(
                        passed=False,
                        rounds_used=ci_fix_rounds_used,
                        detail="Diff guard failed: " + "; ".join(f.message for f in non_split_findings),
                        last_engine=active_engine,
                        checked_sha=checked_sha,
                        expected_base_sha=expected_base_sha,
                        contributing_engines=list(contributing_engines),
                        effective_risk_class=effective_risk_class,
                        block_reason="diff_guard_failed",
                    )

                # If this task was retried after an unresolved_p1_findings block, never let a new
                # reviewer approve the exact unchanged commit; route into review-fix first.
                if pending_findings_text and (
                    not pending_blocked_sha or checked_sha == pending_blocked_sha
                ):
                    if not pending_blocked_sha:
                        pending_blocked_sha = checked_sha
                    if review_fix_rounds_used >= effective_max_review_fix_rounds:
                        detail = (
                            pending_findings_text
                            if pending_findings_text.startswith("Unresolved P1 review findings:")
                            else f"Unresolved P1 review findings: {pending_findings_text}"
                        )
                        return CiWatchResult(
                            passed=False,
                            rounds_used=ci_fix_rounds_used,
                            detail=detail,
                            last_engine=active_engine,
                            review_findings=review_findings,
                            checked_sha=checked_sha,
                            expected_base_sha=expected_base_sha,
                            contributing_engines=list(contributing_engines),
                            effective_risk_class=effective_risk_class,
                            block_reason="unresolved_p1_findings",
                        )
                    review_fix_rounds_used += 1
                    active_engine, fix_err = await self._run_review_fix_round(
                        worktree_dir=worktree_dir,
                        phase_id=phase_id,
                        branch=branch,
                        guardrail_header=guardrail_header,
                        findings_text=pending_findings_text,
                        reviewer_label="previous review",
                        changed_files=changed_files,
                        round_num=ci_fix_rounds_used,
                        review_round_num=review_fix_rounds_used,
                        active_engine=active_engine,
                        task_id_val=task_id_val,
                        effective_risk_class=effective_risk_class,
                        allowed_runner_ids=allowed_runner_ids,
                        contributing_engines=contributing_engines,
                        all_contributing_providers=all_contributing_providers,
                        review_findings=review_findings,
                        on_status_change=on_status_change,
                        before_push=before_push,
                        checked_sha=checked_sha,
                    )
                    if fix_err is not None:
                        return fix_err
                    continue

                if task_contract is not None:
                    raw_factors = task_contract.get("risk_factors_json")
                    try:
                        risk_factors = json.loads(str(raw_factors)) if raw_factors else None
                    except Exception:
                        risk_factors = None
                    classification = classify_task_risk(
                        diff_entries,
                        diff_text,
                        base_risk_class=effective_risk_class,
                        risk_factors=risk_factors,
                        critical_paths=critical_paths,
                    )
                    effective_risk_class = classification.risk_class
                    task_row = self.store.get_task(task_id_val) if task_id_val else None
                    must_codex_review = (
                        bool(require_codex_review)
                        if require_codex_review is not None
                        else bool((task_row or {}).get("require_codex_review", 0))
                    )

                    if must_codex_review or bool(pending_findings_text) or (require_independent_reviewer and classification.requires_independent_review):
                        if must_codex_review:
                            codex_name, codex_runner, codex_why = self.select_required_codex_reviewer(
                                contributing_providers=all_contributing_providers,
                                risk_class=effective_risk_class,
                                task_id=task_id_val,
                            )
                            if codex_runner is None or codex_name is None:
                                # Owner rule (6 Dec 2026): Codex is preferred; when it cannot review
                                # (it wrote code, or it is unavailable), another independent AI reviews.
                                fb_name, fb_runner = self.select_reviewer(
                                    active_engine,
                                    contributing_providers=all_contributing_providers,
                                    risk_class=effective_risk_class,
                                    task_id=task_id_val,
                                )
                                if fb_runner is None or fb_name is None:
                                    return CiWatchResult(
                                        passed=False,
                                        rounds_used=ci_fix_rounds_used,
                                        detail=(
                                            "No independent reviewer is available for this exact head: "
                                            f"{codex_why}, and no other provider that did not write this branch can review it."
                                            + (f" Why: {self.last_reviewer_block}." if self.last_reviewer_block else "")
                                        ),
                                        last_engine=active_engine,
                                        checked_sha=checked_sha,
                                        expected_base_sha=expected_base_sha,
                                        contributing_engines=list(contributing_engines),
                                        effective_risk_class=effective_risk_class,
                                        block_reason="codex_review_required",
                                    )
                                logger.info("Codex cannot review (%s); %s reviews instead", codex_why, fb_name)
                                codex_name, codex_runner = fb_name, fb_runner
                            rev_engine_name, reviewer = codex_name, codex_runner
                        else:
                            rev_engine_name, reviewer = self.select_reviewer(
                                active_engine,
                                contributing_providers=all_contributing_providers,
                                risk_class=effective_risk_class,
                                task_id=task_id_val,
                            )
                        if not reviewer or not rev_engine_name:
                            return CiWatchResult(
                                passed=False,
                                rounds_used=ci_fix_rounds_used,
                                detail=(
                                    f"No independent reviewer available for risk class '{effective_risk_class}' "
                                    f"outside contributing providers {sorted(all_contributing_providers)}."
                                    + (f" Why: {self.last_reviewer_block}." if self.last_reviewer_block else "")
                                ),
                                last_engine=active_engine,
                                checked_sha=checked_sha,
                                expected_base_sha=expected_base_sha,
                                contributing_engines=list(contributing_engines),
                                effective_risk_class=effective_risk_class,
                                block_reason="no_independent_reviewer",
                            )

                        if on_status_change:
                            on_status_change(f"REVIEWING ({rev_engine_name})")

                        rev_provider = provider_for_engine(rev_engine_name)
                        engine_tiers_lookup = {
                            str(e.get("id") or ""): str(e.get("cost_tier") or "")
                            for e in self.store.list_engines()
                            if e.get("id")
                        }
                        rev_tier = tier_for_engine(
                            rev_engine_name,
                            explicit_tier=engine_tiers_lookup.get(rev_engine_name) or None,
                        )
                        contract_json = str(
                            task_contract.get("canonical_json")
                            or canonical_contract_json(task_contract)
                        )

                        # Strict input isolation: raw diff + frozen contract ONLY (no PR narrative)
                        review_prompt = build_isolated_review_prompt(
                            file_line_counts=changed_file_line_counts(diff_text, worktree_dir),
                            contract_canonical_json=contract_json,
                            raw_diff=diff_text,
                            head_sha=checked_sha,
                            standards_section=reviewer_standards(self.store, self.events, phase_id),
                            prior_blocking_findings=pending_findings_text,
                        )
                        rev_t0 = active_time()
                        rev_res = await reviewer.run(review_prompt, worktree_dir, effort="low", timeout_seconds=900)
                        await asyncio.sleep(0)
                        rev_elapsed = round(active_time() - rev_t0, 3)
                        validated = parse_and_validate_review_output(
                            rev_res.stdout or "",
                            worktree_dir=worktree_dir,
                            contract=task_contract,
                            reviewer_engine=rev_engine_name,
                            reviewer_provider=rev_provider,
                            reviewer_tier=rev_tier,
                        )
                        # Retry ONCE with schema/citation errors if invalid (AGENT_PIPELINE §9.2)
                        if (rev_res.rc != 0 or rev_res.timed_out or not validated.valid) and not rev_res.timed_out:
                            retry_errors = validated.errors or [f"Reviewer exited with rc={rev_res.rc}"]
                            retry_prompt = build_isolated_review_prompt(
                                file_line_counts=changed_file_line_counts(diff_text, worktree_dir),
                                contract_canonical_json=contract_json,
                                raw_diff=diff_text,
                                head_sha=checked_sha,
                                standards_section=reviewer_standards(self.store, self.events, phase_id),
                                retry_validation_errors=retry_errors,
                                prior_blocking_findings=pending_findings_text,
                            )
                            rev_t1 = active_time()
                            rev_res = await reviewer.run(retry_prompt, worktree_dir, effort="low", timeout_seconds=900)
                            await asyncio.sleep(0)
                            rev_elapsed = round(rev_elapsed + (active_time() - rev_t1), 3)
                            validated = parse_and_validate_review_output(
                                rev_res.stdout or "",
                                worktree_dir=worktree_dir,
                                contract=task_contract,
                                reviewer_engine=rev_engine_name,
                                reviewer_provider=rev_provider,
                                reviewer_tier=rev_tier,
                            )

                        if task_id_val:
                            rev_raw_out = rev_res.stdout if rev_res.rc == 0 else rev_res.stderr
                            rev_tin, rev_tout = parse_cli_usage(rev_raw_out or "")
                            rev_eng_row = self.store.get_engine(rev_engine_name)
                            rev_model = (
                                str(rev_eng_row.get("model") or "")
                                if rev_eng_row
                                else getattr(reviewer, "model", "") or rev_engine_name
                            )
                            self.economics.record_ledger_event(
                                task_id=task_id_val,
                                role="reviewer",
                                engine_id=rev_engine_name,
                                provider=rev_provider,
                                model=rev_model,
                                risk_class=effective_risk_class,
                                tokens_in=rev_tin or (len(review_prompt) // 4),
                                tokens_out=rev_tout or (len(rev_raw_out or "") // 4),
                                wall_seconds=rev_elapsed,
                                outcome="ok" if (rev_res.rc == 0 and not rev_res.timed_out and validated.valid) else "retry",
                            )

                        # Stop audit M3: a reviewer whose output stays invalid after its retry hands the
                        # review to another independent AI before the phase stops.
                        if rev_res.rc != 0 or rev_res.timed_out or not validated.valid:
                            alt_name, alt_runner = self.select_reviewer(
                                active_engine,
                                contributing_providers=set(all_contributing_providers) | {rev_provider},
                                risk_class=effective_risk_class,
                                task_id=task_id_val,
                            )
                            if alt_runner is not None and alt_name and alt_name != rev_engine_name:
                                logger.info("%s gave an invalid review; %s reviews instead", rev_engine_name, alt_name)
                                if on_status_change:
                                    on_status_change(f"REVIEWING ({alt_name})")
                                rev_engine_name, reviewer = alt_name, alt_runner
                                rev_provider = provider_for_engine(alt_name)
                                rev_tier = tier_for_engine(alt_name, explicit_tier=engine_tiers_lookup.get(alt_name) or None)
                                rev_t2 = active_time()
                                handoff_attempt = SafeRecorder(self.store).begin(
                                    "M3_reviewer_handoff", f"hand the review to {alt_name}", category="invalid_output",
                                    value="invalid_review_output", excerpt="the first reviewer's output was invalid",
                                    phase_id=phase_id, task_id=task_id_val,
                                )
                                try:
                                    rev_res = await reviewer.run(review_prompt, worktree_dir, effort="low", timeout_seconds=900)
                                    await asyncio.sleep(0)
                                except BaseException:
                                    # A pause cancels the phase task mid-review; close the attempt before propagating.
                                    SafeRecorder(self.store).finish(
                                        handoff_attempt, "INCONCLUSIVE", evidence="review cancelled by pause or stop",
                                    )
                                    raise
                                rev_elapsed = round(rev_elapsed + (active_time() - rev_t2), 3)
                                validated = parse_and_validate_review_output(
                                    rev_res.stdout or "",
                                    worktree_dir=worktree_dir,
                                    contract=task_contract,
                                    reviewer_engine=rev_engine_name,
                                    reviewer_provider=rev_provider,
                                    reviewer_tier=rev_tier,
                                )
                                # A valid review from another AI is delivery, not proof the phase is fixed: the
                                # downstream gates still decide, so the attempt stays INCONCLUSIVE until a verifier exists.
                                handoff_ok = rev_res.rc == 0 and not rev_res.timed_out and validated.valid
                                SafeRecorder(self.store).finish(
                                    handoff_attempt,
                                    "INCONCLUSIVE" if handoff_ok else "FAILED",
                                    evidence=("valid review output; downstream verdict not yet verified" if handoff_ok
                                              else "the second reviewer's output was also unusable"),
                                )
                                if task_id_val:
                                    alt_raw = rev_res.stdout if rev_res.rc == 0 else rev_res.stderr
                                    alt_tin, alt_tout = parse_cli_usage(alt_raw or "")
                                    alt_row = self.store.get_engine(alt_name)
                                    self.economics.record_ledger_event(
                                        task_id=task_id_val,
                                        role="reviewer",
                                        engine_id=alt_name,
                                        provider=rev_provider,
                                        model=str(alt_row.get("model") or "") if alt_row else getattr(reviewer, "model", "") or alt_name,
                                        risk_class=effective_risk_class,
                                        tokens_in=alt_tin or (len(review_prompt) // 4),
                                        tokens_out=alt_tout or (len(alt_raw or "") // 4),
                                        wall_seconds=round(active_time() - rev_t2, 3),
                                        outcome="ok" if (rev_res.rc == 0 and not rev_res.timed_out and validated.valid) else "retry",
                                    )

                        if rev_res.rc == 0 and not rev_res.timed_out and not validated.valid:
                            # A line number past the end of a real file is a reviewer slip, not a reason to stop:
                            # keep the finding with the line moved to the file's end and say so in its message.
                            salvaged = parse_and_validate_review_output(
                                rev_res.stdout or "",
                                worktree_dir=worktree_dir,
                                contract=task_contract,
                                reviewer_engine=rev_engine_name,
                                reviewer_provider=rev_provider,
                                reviewer_tier=rev_tier,
                                clamp_stale_lines=True,
                            )
                            if salvaged.valid:
                                logger.warning("%s cited lines past the end of files; kept them at the file end",
                                               rev_engine_name)
                                validated = salvaged

                        if rev_res.rc != 0 or rev_res.timed_out or not validated.valid:
                            err_detail = "; ".join(validated.errors) if validated.errors else f"rc={rev_res.rc}"
                            return CiWatchResult(
                                passed=False,
                                rounds_used=ci_fix_rounds_used,
                                detail=f"Independent review output invalid: {err_detail}",
                                last_engine=active_engine,
                                checked_sha=checked_sha,
                                expected_base_sha=expected_base_sha,
                                reviewer_engine=rev_engine_name,
                                reviewer_provider=rev_provider,
                                reviewer_tier=rev_tier,
                                contributing_engines=list(contributing_engines),
                                effective_risk_class=effective_risk_class,
                                block_reason="invalid_review_output",
                                review_result=validated,
                            )

                        validated_review = validated
                        review_findings = [
                            ReviewFinding(
                                priority=f.priority,
                                message=f.message,
                                file_path=f.file,
                                line=f.line,
                                kind=f.kind,
                                acceptance_criteria_id=f.acceptance_criteria_id,
                            )
                            for f in validated.findings
                        ]
                        p1_findings = [f for f in review_findings if f.priority == "P1"]

                        if p1_findings or validated.verdict == "CHANGES":
                            findings_text = "\n".join(
                                f"- [{f.priority}] {f.file_path or ''}:{f.line or ''} {f.message}"
                                for f in (p1_findings or review_findings)
                            ) or (validated.summary or "Reviewer requested changes")
                            pending_findings_text = findings_text
                            pending_blocked_sha = checked_sha
                            if task_id_val:
                                self.store.set_setting(
                                    f"task.pending_review_findings.{task_id_val}",
                                    json.dumps({"findings": pending_findings_text, "blocked_sha": pending_blocked_sha}),
                                )
                            if review_fix_rounds_used >= effective_max_review_fix_rounds:
                                findings_detail_text = (
                                    "; ".join(f.message for f in (p1_findings or review_findings))
                                    or validated.summary
                                    or "Reviewer requested changes"
                                )
                                return CiWatchResult(
                                    passed=False,
                                    rounds_used=ci_fix_rounds_used,
                                    detail=f"Unresolved P1 review findings: {findings_detail_text}",
                                    last_engine=active_engine,
                                    review_findings=review_findings,
                                    checked_sha=checked_sha,
                                    expected_base_sha=expected_base_sha,
                                    reviewer_engine=rev_engine_name,
                                    reviewer_provider=rev_provider,
                                    reviewer_tier=rev_tier,
                                    contributing_engines=list(contributing_engines),
                                    effective_risk_class=effective_risk_class,
                                    block_reason="unresolved_p1_findings",
                                    review_result=validated,
                                )

                            review_fix_rounds_used += 1
                            active_engine, fix_err = await self._run_review_fix_round(
                                worktree_dir=worktree_dir,
                                phase_id=phase_id,
                                branch=branch,
                                guardrail_header=guardrail_header,
                                findings_text=findings_text,
                                reviewer_label=rev_engine_name,
                                changed_files=changed_files,
                                round_num=ci_fix_rounds_used,
                                review_round_num=review_fix_rounds_used,
                                active_engine=active_engine,
                                task_id_val=task_id_val,
                                effective_risk_class=effective_risk_class,
                                allowed_runner_ids=allowed_runner_ids,
                                contributing_engines=contributing_engines,
                                all_contributing_providers=all_contributing_providers,
                                review_findings=review_findings,
                                on_status_change=on_status_change,
                                before_push=before_push,
                                checked_sha=checked_sha,
                            )
                            if fix_err is not None:
                                return fix_err
                            continue

                        verified_reviewer_engine = rev_engine_name
                        verified_reviewer_provider = rev_provider
                        verified_reviewer_tier = rev_tier
                        if validated_review.valid and validated_review.verdict == "APPROVE" and not p1_findings:
                            pending_findings_approved = True
                else:
                    # Legacy non-contract review mode (still enforces provider independence, no self-fallback)
                    rev_engine_name, reviewer = self.select_reviewer(
                        active_engine,
                        contributing_providers=all_contributing_providers,
                    )
                    if reviewer and rev_engine_name:
                        if on_status_change:
                            on_status_change(f"REVIEWING ({rev_engine_name})")
                        prior_note = (
                            f"\nPrior blocking findings (verify every item is resolved before approving):\n{pending_findings_text}\n"
                            if pending_findings_text
                            else ""
                        )
                        review_prompt = (
                            f"Perform an independent code review of this PR branch `{branch}`.\n"
                            f"Check for bugs, crash hazards, accessibility issues (<48dp), and security flaws.\n"
                            f"Mark any blocking issues with [P1] and non-blocking nits with [P2].\n"
                            f"{prior_note}"
                            f"Diff:\n```\n{diff_text[-3000:]}\n```"
                        )
                        rev_res = await reviewer.run(review_prompt, worktree_dir, effort="low", timeout_seconds=900)
                        await asyncio.sleep(0)
                        review_findings = parse_review_findings(f"{rev_res.stdout}\n{rev_res.stderr}")
                        p1_findings = [f for f in review_findings if f.priority == "P1"]

                        # P1 gate: any open P1 blocks merge -> trigger one fix round
                        if p1_findings:
                            findings_text = "\n".join(f"- {f.message}" for f in p1_findings)
                            pending_findings_text = findings_text
                            pending_blocked_sha = checked_sha
                            if task_id_val:
                                self.store.set_setting(
                                    f"task.pending_review_findings.{task_id_val}",
                                    json.dumps({"findings": pending_findings_text, "blocked_sha": pending_blocked_sha}),
                                )
                        if p1_findings and review_fix_rounds_used >= effective_max_review_fix_rounds:
                            return CiWatchResult(
                                passed=False, rounds_used=ci_fix_rounds_used,
                                detail="Unresolved P1 review findings: " + "; ".join(f.message for f in p1_findings),
                                last_engine=active_engine, review_findings=review_findings,
                                checked_sha=checked_sha,
                                contributing_engines=list(contributing_engines),
                                block_reason="unresolved_p1_findings",
                            )
                        if p1_findings:
                            review_fix_rounds_used += 1
                            if on_status_change:
                                on_status_change("FIXING_REVIEW_P1")
                            fix_review_prompt = (
                                f"{guardrail_header}\n\nIndependent reviewer ({rev_engine_name}) found blocking [P1] issues:\n"
                                f"{findings_text}\n\nFix all P1 issues, commit, and push to `{branch}` (if GitHub is unreachable, commit locally; Night-Shift pushes)."
                            )
                            prompt_path = worktree_dir / ".nightshift_prompt.md"
                            fix_review_prompt = append_lessons(
                                fix_review_prompt, store=self.store, events=self.events, phase_id=phase_id,
                                task_id=task_id_val, stage="review_fix",
                                context=lambda: task_context(self.store, phase_id, changed_files, "review_p1"),
                            )
                            prompt_path.write_text(fix_review_prompt, encoding="utf-8")

                            if not self.scheduler.has_run_budget_remaining():
                                return CiWatchResult(passed=False, rounds_used=ci_fix_rounds_used, detail="Runaway protection: max AI invocations per run reached during review fix.", last_engine=active_engine, review_findings=review_findings, contributing_engines=list(contributing_engines))
                            choice = self.scheduler.select_engine(
                                phase_id=phase_id,
                                step_kind="fix_ci",
                                current_engine=active_engine,
                                task_id=task_id_val,
                                risk_class=base_risk_for_routing,
                                role="review_fixer",
                                allowed_engines=allowed_runner_ids,
                                enforce_pipeline_safeguards=True,
                            )
                            if not choice:
                                return CiWatchResult(passed=False, rounds_used=ci_fix_rounds_used, detail="No engine available for review fix.", last_engine=active_engine, review_findings=review_findings, contributing_engines=list(contributing_engines))
                            active_engine = choice.engine
                            runner_obj = self._runner_for(active_engine)
                            if not runner_obj:
                                return CiWatchResult(passed=False, rounds_used=ci_fix_rounds_used, detail=f"Selected review fixer {active_engine} is unavailable.", last_engine=active_engine, review_findings=review_findings, contributing_engines=list(contributing_engines))
                            self.scheduler.record_invocation()
                            if task_id_val:
                                self.store.increment_task_counter(task_id_val, "review_fix_rounds")
                            self.scheduler.quota_ledger.record_usage(active_engine, choice.model, event="dispatch")
                            timeout = self.scheduler.invocation_timeout_seconds(phase_id, active_engine, 1800)
                            if active_engine not in contributing_engines:
                                contributing_engines.append(active_engine)
                            fix_prov = provider_for_engine(active_engine)
                            if fix_prov:
                                all_contributing_providers.add(fix_prov)
                            await runner_obj.run(fix_review_prompt, worktree_dir, model=choice.model or None, effort=choice.effort, timeout_seconds=timeout)
                            await asyncio.sleep(0)
                            push_res = self.push_fixer_work(
                                worktree_dir, branch, f"review fix round {review_fix_rounds_used}", before_push=before_push
                            )
                            pushed = bool(push_res[0]) if isinstance(push_res, tuple) else (True if push_res is None else bool(push_res))
                            if not pushed:
                                return CiWatchResult(
                                    passed=False,
                                    rounds_used=ci_fix_rounds_used,
                                    detail=f"Unresolved P1 review findings (review fix round {review_fix_rounds_used} push failed): {findings_text}",
                                    last_engine=active_engine,
                                    review_findings=review_findings,
                                    checked_sha=checked_sha,
                                    contributing_engines=list(contributing_engines),
                                    block_reason="unresolved_p1_findings",
                                )
                            # Re-verify CI after review fix
                            continue

                        if rev_res.rc == 0 and not rev_res.timed_out and not p1_findings:
                            verified_reviewer_engine = rev_engine_name
                            verified_reviewer_provider = provider_for_engine(rev_engine_name)
                            verified_reviewer_tier = tier_for_engine(rev_engine_name)
                            pending_findings_approved = True

                pr_snap = self.vcs.find_open_pr(repo, branch)
                if not checked_sha or not pr_snap or str(pr_snap.get("headRefOid") or "") != checked_sha:
                    publish(checked_sha, [CiObservation(
                        head_sha=checked_sha, status="head_changed",
                        observed_sha=str((pr_snap or {}).get("headRefOid") or ""),
                        note="The pull request head changed while CI and review were running.",
                    )])
                    return CiWatchResult(passed=False, detail="PR head changed or could not be verified during CI and review.", last_engine=active_engine, contributing_engines=list(contributing_engines))
                try:
                    ci_jobs = self.vcs.get_commit_ci_checks(repo, checked_sha, branch=branch)
                except Exception as exc:  # noqa: BLE001
                    # The checks went green but their results cannot be read back, so the exact-commit evidence
                    # cannot be verified. Fail closed: nothing is merged on a result NightShift could not read.
                    publish(checked_sha, [CiObservation(
                        head_sha=checked_sha, status="unavailable",
                        note=f"Could not read CI results: {type(exc).__name__}",
                    )])
                    return CiWatchResult(
                        passed=False,
                        detail=f"CI reported green but NightShift could not read the check results to verify them ({type(exc).__name__}).",
                        last_engine=active_engine,
                        checked_sha=checked_sha,
                        contributing_engines=list(contributing_engines),
                        block_reason="ci_results_unreadable",
                        next_step="Check the CI provider is reachable, then run the phase again",
                    )
                if pending_findings_text and not pending_findings_approved:
                    return CiWatchResult(
                        passed=False,
                        rounds_used=ci_fix_rounds_used,
                        detail=(
                            "Cannot pass review gate while pending P1 review findings lack independent "
                            "approval on the current head."
                        ),
                        last_engine=active_engine,
                        checked_sha=checked_sha,
                        expected_base_sha=expected_base_sha,
                        contributing_engines=list(contributing_engines),
                        effective_risk_class=effective_risk_class,
                        block_reason="no_independent_reviewer" if not verified_reviewer_engine else "unresolved_p1_findings",
                    )
                return CiWatchResult(
                    passed=True,
                    flaky=flaky_detected,
                    rounds_used=ci_fix_rounds_used,
                    detail=f"CI green: {ci_msg}",
                    last_engine=active_engine,
                    review_findings=review_findings,
                    checked_sha=checked_sha,
                    expected_base_sha=expected_base_sha,
                    ci_jobs=ci_jobs,
                    reviewer_engine=verified_reviewer_engine,
                    reviewer_provider=verified_reviewer_provider,
                    reviewer_tier=verified_reviewer_tier,
                    contributing_engines=list(contributing_engines),
                    effective_risk_class=effective_risk_class,
                    review_result=validated_review,
                )

            # CI failed: check if retries exhausted
            if ci_fix_rounds_used >= max_retries:
                return CiWatchResult(
                    passed=False,
                    rounds_used=ci_fix_rounds_used,
                    detail=f"CI failed after {max_retries} fix attempts. Last error: {ci_msg}",
                    last_engine=active_engine,
                )

            # Pull failed CI log. CircleCI projects have no GitHub Actions log, so read the failed
            # CircleCI steps too: a fixer that never sees the failing tests cannot fix them.
            failed_log = self.vcs.get_failed_ci_log(repo, branch)
            code_check_names: list[str] = []
            evidence_failing = False
            if failure is not None and self.evidence_ops is not None:
                code_check_names = [c.name for c in failure.code]
                evidence_failing = bool(failure.evidence)
                circle_log = self.evidence_ops.failed_log([c.link for c in failure.code])
                if circle_log:
                    gh_log_useful = bool(failed_log) and not failed_log.startswith(("No failed workflow", "Could not list"))
                    failed_log = circle_log + ("\n\n" + failed_log if gh_log_useful else "")
            if look_feedback:
                failed_log = look_feedback + "\n\n" + failed_log

            # No-progress detector: the same failure after a fix round means the fixes are not working.
            # The first stall switches to another engine for fresh eyes; a second stall parks the phase.
            stalled_rotate = False
            signature = failure_signature(code_check_names or [ci_msg[:80]], failed_log)
            if progress is not None and ci_fix_rounds_used > 0 and progress.record(signature):
                if rotated_for_stall:
                    lesson_id = self.save_stall_lesson(phase_id, phase_title, signature, failed_log, contributing_engines)
                    return CiWatchResult(
                        passed=False,
                        rounds_used=ci_fix_rounds_used,
                        detail=(
                            "CI fixes stopped making progress: the same failure came back round after round, "
                            f"also with a second engine. Saved lesson {lesson_id}. Failure: {_first_error(failed_log)}"
                        ),
                        last_engine=active_engine,
                        checked_sha=checked_sha,
                        contributing_engines=list(contributing_engines),
                        block_reason="ci_no_progress",
                        next_step="Read the saved lesson and the failing tests; the test or the plan may need a change",
                    )
                rotated_for_stall = True
                stalled_rotate = True
                progress = ProgressTracker(no_progress_rounds)
                progress.record(signature)
            elif progress is not None and ci_fix_rounds_used == 0:
                progress.record(signature)

            # Stage 4 TRIAGE on small_job_ladder (AGENT_PIPELINE §2, §7.2 — Phase 8f)
            triage_block = ""
            if task_contract is not None:
                from nightshift.engine.pipeline_triage import run_triage_stage

                if on_status_change:
                    on_status_change(f"TRIAGING_CI_{ci_fix_rounds_used + 1}")
                triage_res = await run_triage_stage(
                    failing_log=failed_log,
                    workdir=worktree_dir,
                    runners=self.runners,
                    store=self.store,
                    router=self.scheduler.router,
                    task_id=task_id_val,
                    risk_class=base_risk_for_routing,
                    job_name=f"PR #{pr_number} CI",
                )
                triage_block = f"\n\nStage 4 Triage Summary (<= 10 lines):\n{triage_res.render()}\n"

            # Same-error detector & engine rotation (BLUEPRINT 5d):
            # Rotate engine after 2 failed rounds by the same engine
            engine_failure_count += 1
            rotate, park = self.scheduler.same_error_detector.record_error(phase_id, active_engine, failed_log)
            rotate = rotate or stalled_rotate
            if park:
                return CiWatchResult(
                    passed=False,
                    rounds_used=ci_fix_rounds_used + 1,
                    detail=f"Phase parked: identical failure signature across 3 engines. Log: {failed_log[:200]}",
                    last_engine=active_engine,
                )

            selected_fix_choice = None
            if engine_failure_count >= 2 or rotate:
                # Rotate engine to fresh eyes
                new_choice = self.scheduler.select_engine(
                    phase_id=phase_id,
                    step_kind="fix_ci",
                    current_engine=active_engine,
                    exclude_engines={active_engine},
                    task_id=task_id_val,
                    risk_class=base_risk_for_routing,
                    role="fixer",
                    allowed_engines=allowed_runner_ids,
                    enforce_pipeline_safeguards=True,
                )
                if new_choice:
                    selected_fix_choice = new_choice
                    active_engine = new_choice.engine
                    engine_failure_count = 0
                else:
                    # Fall back to checking if any eligible engine (including active) is allowed
                    fallback_choice = self.scheduler.select_engine(
                        phase_id=phase_id,
                        step_kind="fix_ci",
                        current_engine=active_engine,
                        task_id=task_id_val,
                        risk_class=base_risk_for_routing,
                        role="fixer",
                        allowed_engines=allowed_runner_ids,
                        enforce_pipeline_safeguards=True,
                    )
                    if not fallback_choice:
                        return CiWatchResult(passed=False, rounds_used=ci_fix_rounds_used, detail="No eligible engine available for CI fix.", last_engine=active_engine)
                    selected_fix_choice = fallback_choice
                    active_engine = fallback_choice.engine
            else:
                # Fast switch-back at CI-fix round boundary (BLUEPRINT 5c)
                sb_choice = self.scheduler.select_engine(
                    phase_id=phase_id,
                    step_kind="fix_ci",
                    current_engine=active_engine,
                    task_id=task_id_val,
                    risk_class=base_risk_for_routing,
                    role="fixer",
                    allowed_engines=allowed_runner_ids,
                    enforce_pipeline_safeguards=True,
                )
                if sb_choice:
                    selected_fix_choice = sb_choice
                    if sb_choice.engine != active_engine:
                        engine_failure_count = 0
                    active_engine = sb_choice.engine
                else:
                    return CiWatchResult(passed=False, rounds_used=ci_fix_rounds_used, detail="No engine available for CI fix.", last_engine=active_engine)

            if not self.scheduler.has_run_budget_remaining():
                return CiWatchResult(
                    passed=False,
                    rounds_used=ci_fix_rounds_used,
                    detail="Runaway protection: max AI invocations per run reached during CI fix.",
                    last_engine=active_engine,
                )

            if on_status_change:
                on_status_change(f"AUTO_FIX_{ci_fix_rounds_used + 1} ({active_engine})")

            # Check for merge conflicts with main first (rebase-free update per BLUEPRINT 5d)
            merge_ok, merge_msg = self.vcs.merge_main_into_branch(worktree_dir)
            conflict_note = ""
            if not merge_ok:
                conflict_note = f"\n\nMERGE CONFLICT with origin/main: {merge_msg}\nResolve conflicts before pushing."

            evidence_note = (
                "\n\nThe UI contract check also fails because screenshot evidence for this head is not in "
                "place yet. Ignore it: Night-Shift adds the evidence after the code checks pass. Do not edit "
                "the PR description, the evidence branch or the gate scripts."
                if evidence_failing else ""
            )
            look_note = "\n\nThis round fixes how the screen looks, not a failing test." if look_feedback else ""
            look_feedback = ""
            fix_prompt = (
                f"{guardrail_header}\n\nCI failed on PR #{pr_number} (branch `{branch}`).\n"
                f"Fix the root cause, commit, and push to `{branch}`.{conflict_note}{triage_block}{evidence_note}{look_note}\n\n"
                f"Failed CI log (failing tests first, then the tail):\n```\n{failed_log[:8000]}\n```"
            )
            prompt_file = worktree_dir / ".nightshift_prompt.md"
            fix_prompt = append_lessons(
                fix_prompt, store=self.store, events=self.events, phase_id=phase_id,
                task_id=task_id_val, stage="ci_fix",
                context=lambda: task_context(self.store, phase_id, self.vcs.list_changed_files(worktree_dir),
                                             "merge_conflict" if not merge_ok else None),
            )
            prompt_file.write_text(fix_prompt, encoding="utf-8")

            runner = self._runner_for(active_engine)
            if not runner:
                return CiWatchResult(passed=False, rounds_used=ci_fix_rounds_used, detail=f"Selected CI fixer {active_engine} is unavailable.", last_engine=active_engine)

            sha_before = self.vcs.remote_branch_sha(local_repo, branch)
            self.scheduler.record_invocation()
            if task_id_val:
                self.store.increment_task_counter(task_id_val, "ci_fix_rounds")
            if active_engine not in contributing_engines:
                contributing_engines.append(active_engine)
            fix_prov = provider_for_engine(active_engine)
            if fix_prov:
                all_contributing_providers.add(fix_prov)
            fix_timeout = self.scheduler.invocation_timeout_seconds(phase_id, active_engine, 2400)
            ci_fix_t0 = active_time()
            ci_fix_res = await runner.run(
                f"Read and fix the CI failure in .nightshift_prompt.md, commit, and push to {branch}.",
                worktree_dir,
                model=(selected_fix_choice.model if selected_fix_choice else None) or None,
                effort=(selected_fix_choice.effort if selected_fix_choice else "medium"),
                timeout_seconds=fix_timeout,
            )
            await asyncio.sleep(0)
            if task_id_val:
                ci_fix_raw = ci_fix_res.stdout if ci_fix_res.rc == 0 else ci_fix_res.stderr
                ci_tin, ci_tout = parse_cli_usage(ci_fix_raw or "")
                self.economics.record_ledger_event(
                    task_id=task_id_val,
                    role="fixer",
                    engine_id=active_engine,
                    model=(selected_fix_choice.model if selected_fix_choice else "") or active_engine,
                    risk_class=base_risk_for_routing,
                    tokens_in=ci_tin or (len(fix_prompt) // 4),
                    tokens_out=ci_tout or (len(ci_fix_raw or "") // 4),
                    wall_seconds=round(active_time() - ci_fix_t0, 3),
                    outcome="ok" if ci_fix_res.rc == 0 else "retry",
                )

            # Verify that a new commit was pushed (NO-OP check per BLUEPRINT 5d)
            sha_after = self.vcs.remote_branch_sha(local_repo, branch)
            if not sha_after or sha_after == sha_before:
                # Try checkpointing uncommitted work if runner forgot to push
                self.push_fixer_work(
                    worktree_dir, branch, f"auto-fix round {ci_fix_rounds_used + 1}", before_push=before_push
                )
            self.sync_pr_body(repo, pr_number, worktree_dir)
            ci_fix_rounds_used += 1

        if pending_findings_text:
            detail = (
                pending_findings_text
                if pending_findings_text.startswith("Unresolved P1 review findings:")
                else f"Unresolved P1 review findings: {pending_findings_text}"
            )
            return CiWatchResult(
                passed=False,
                rounds_used=ci_fix_rounds_used,
                detail=detail,
                last_engine=active_engine,
                checked_sha=pending_blocked_sha,
                contributing_engines=list(contributing_engines),
                block_reason="unresolved_p1_findings",
            )

        return CiWatchResult(
            passed=False,
            rounds_used=max_retries,
            detail="Exceeded maximum CI fix rounds.",
            last_engine=active_engine,
        )

    def handle_post_merge_failure(
        self,
        local_repo: Path,
        merge_commit_sha: str,
        phase_id: str,
        failure_log: str,
        repo: str,
    ) -> tuple[bool, str]:
        """Open a revert PR on main build failure without auto-merging (must pass review & MergeGate)."""
        ok, msg = self.vcs.open_revert_pr(repo, local_repo, merge_commit_sha)
        if ok:
            # Park phase with failure log; revert PR stays open for review & MergeGate
            self.store.park_phase(
                phase_id=phase_id,
                reason=f"Post-merge main build failed: {failure_log[:200]}",
                next_step="Review and merge the opened revert PR via MergeGate, then rebase phase branch.",
            )
            return True, f"Reverted {merge_commit_sha[:7]} via open revert PR (awaiting review and MergeGate) and parked phase {phase_id}."
        return False, f"Failed to open revert PR for {merge_commit_sha[:7]}: {msg}"
