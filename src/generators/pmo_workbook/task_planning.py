"""LLM-based WBS task planning with deterministic CPM window-fit checking (SCH-07).

Design:
- LLM proposes a `DeliverableTaskPlan` containing tasks, local dependencies, and
  P50/P80 working-day duration ranges — NEVER calendar dates.
- Structural & graph validation reuses `_has_cycle()` from `dependency_extraction.py`
  to reject cyclic/invalid `depends_on` graphs before they reach the CPM checker.
- Deterministic CPM forward/backward pass validates P50 critical path against the fixed
  milestone deliverable window `[deliv_start, deliv_finish]`.
  - P50 exceeds window -> hard violation; specific feedback is sent back to the LLM
    to revise, up to `max_retries` additional attempts.
  - P50 fits, P80 exceeds window -> passes with per-deliverable risk flag (`MEDIUM` or `HIGH`).
  - Both P50 and P80 fit -> passes with `LOW` risk flag.
- NO fallback template: on hard LLM failure or retry-cap exhaustion, raises
  `TaskPlanningError` carrying actionable diagnostics per failing deliverable.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from datetime import date, timedelta
from typing import Dict, List, Literal, Optional, Sequence, Set

from pydantic import BaseModel, Field, model_validator

from src.config import config
from src.core.interfaces import ILLMClient
from src.core.models import Deliverable, Milestone
from src.generators.pmo_workbook.dependency_extraction import _has_cycle

logger = logging.getLogger(__name__)

RiskLevel = Literal["LOW", "MEDIUM", "HIGH"]

# Concrete P80-overshoot threshold separating MEDIUM (tight) from HIGH (at risk):
# MEDIUM when P80 overshoot <= max(1.0 working day, 25% of available window).
MEDIUM_RISK_MIN_DAYS = 1.0
MEDIUM_RISK_WINDOW_FRACTION = 0.25


class PlannedTask(BaseModel):
    """A single LLM-planned Level 4 WBS task with P50/P80 working-day durations (no dates)."""

    task_id: str = Field(
        description="Short local identifier unique within this deliverable, e.g. 'T1', 'T2'."
    )
    name: str = Field(
        description="Concise action-oriented task name tailored specifically to this deliverable."
    )
    owner_role: str = Field(
        description="Delivery role responsible (e.g. 'Talent PM', 'Delivery Manager', 'Solution Architect', 'Data Engineer', 'Client Stakeholder')."
    )
    depends_on: List[str] = Field(
        default_factory=list,
        description="Local task_id values within this deliverable that must complete before this task starts.",
    )
    duration_p50_days: float = Field(
        gt=0,
        description="Median (50th-percentile) effort duration in working days (Mon-Fri, > 0).",
    )
    duration_p80_days: float = Field(
        gt=0,
        description="Conservative (80th-percentile) effort duration in working days (Mon-Fri); must be >= duration_p50_days.",
    )
    rationale: Optional[str] = Field(
        default=None,
        description="Brief 1-sentence justification for the task or duration estimate.",
    )

    @model_validator(mode="after")
    def _validate_duration_order(self) -> "PlannedTask":
        if self.duration_p80_days < self.duration_p50_days:
            raise ValueError(
                f"Task '{self.task_id}': duration_p80_days ({self.duration_p80_days}) "
                f"must be >= duration_p50_days ({self.duration_p50_days})."
            )
        return self


class DeliverableTaskPlan(BaseModel):
    """Structured LLM output representing the task DAG for a single deliverable."""

    deliverable_id: str = Field(
        description="Exact deliverable ID echoed back from the prompt, e.g. 'DEL-01'."
    )
    tasks: List[PlannedTask] = Field(
        min_length=1,
        description="Ordered or DAG-linked list of concrete execution tasks for this deliverable.",
    )
    planning_notes: Optional[str] = Field(
        default=None,
        description="Optional assumptions made when scoping, parallelizing, or estimating tasks.",
    )


class ScheduledTask(BaseModel):
    """A PlannedTask enriched with deterministic CPM offsets and Mon-Fri calendar dates."""

    task: PlannedTask
    es_p50: float
    ef_p50: float
    es_p80: float
    ef_p80: float
    is_critical_p50: bool
    planned_start: date
    planned_finish: date


class WindowCheckResult(BaseModel):
    """Outcome of structural validation + deterministic CPM window-fit checking."""

    fits_p50: bool
    fits_p80: bool
    available_working_days: int
    critical_path_p50_days: float = 0.0
    critical_path_p80_days: float = 0.0
    p50_overshoot_days: float = 0.0
    p80_overshoot_days: float = 0.0
    critical_path_task_ids: List[str] = Field(default_factory=list)
    risk_flag: RiskLevel = "LOW"
    structural_errors: List[str] = Field(default_factory=list)
    violation_message: Optional[str] = None
    scheduled_tasks: List[ScheduledTask] = Field(default_factory=list)


class TaskPlanEscalation(BaseModel):
    """Actionable diagnostic record emitted when a deliverable's task plan fails to converge."""

    deliverable_id: str
    deliverable_name: str
    milestone_id: str
    reason: Literal["llm_unavailable", "llm_error", "schema_invalid", "window_infeasible", "missing_dates"]
    attempts: int
    available_working_days: Optional[int] = None
    window_start: Optional[date] = None
    window_finish: Optional[date] = None
    last_p50_days: Optional[float] = None
    last_p80_days: Optional[float] = None
    last_violations: List[str] = Field(default_factory=list)
    recommended_actions: List[str] = Field(default_factory=list)

    def format_note(self) -> str:
        """Render a concise, human-actionable diagnostic string for ArtifactState.notes."""
        start_str = self.window_start.isoformat() if self.window_start is not None else "None"
        finish_str = self.window_finish.isoformat() if self.window_finish is not None else "None"
        if self.available_working_days is not None:
            window_part = (
                f" Window: {start_str} to {finish_str} "
                f"({self.available_working_days} working days)."
            )
        else:
            window_part = f" Window: {start_str} to {finish_str}."
        p_part = ""
        if self.last_p50_days is not None:
            overshoot = (
                self.last_p50_days - self.available_working_days
                if self.available_working_days is not None
                else None
            )
            over_str = f" (+{overshoot:.1f}d over)" if overshoot is not None and overshoot > 0 else ""
            p80_str = f", P80={self.last_p80_days:.1f}d" if self.last_p80_days is not None else ""
            p_part = f" Last critical path: P50={self.last_p50_days:.1f}d{over_str}{p80_str}."

        blocker_part = ""
        if self.last_violations:
            joined = " | ".join(v.strip().replace("\n", " ") for v in self.last_violations[:3] if v and v.strip())
            if joined:
                blocker_part = f" Blockers: {joined}."

        actions_part = ""
        if self.recommended_actions:
            actions_part = f" Suggested actions: {'; '.join(self.recommended_actions)}."

        return (
            f"SCH-07 ({self.deliverable_id} '{self.deliverable_name}', {self.milestone_id}): "
            f"{self.reason} after {self.attempts} attempt(s).{window_part}{p_part}{blocker_part}{actions_part}"
        )


class DeliverableTaskPlanResult(BaseModel):
    """Validated and scheduled task plan for a single deliverable."""

    deliverable_id: str
    plan: DeliverableTaskPlan
    check: WindowCheckResult
    attempts: int
    provider_used: Optional[str] = None
    provider_matches_default: Optional[bool] = None
    provider_selection: Optional[str] = None


class TaskPlanningError(RuntimeError):
    """Raised when one or more deliverables fail SCH-07 task planning (no fallback template)."""

    def __init__(
        self,
        escalations: List[TaskPlanEscalation],
        partial_plans: Optional[Dict[str, DeliverableTaskPlanResult]] = None,
        milestone_risk_flags: Optional[Dict[str, RiskLevel]] = None,
    ) -> None:
        self.escalations = escalations
        self.partial_plans = partial_plans or {}
        self.milestone_risk_flags = milestone_risk_flags or {}
        self.escalation_notes = [e.format_note() for e in escalations]
        super().__init__("\n".join(self.escalation_notes))


TASK_PLANNING_SYSTEM_PROMPT = """You are a senior PMO Delivery Lead creating a realistic, deliverable-specific Level 4 WBS task plan.
CRITICAL RULES:
- Return ONLY tasks, local task_id dependencies (`depends_on`), and P50/P80 working-day duration estimates.
- NEVER include or invent calendar dates — dates are computed deterministically from your durations and dependencies.
- Tailor every task name specifically to the deliverable's actual nature (e.g., discovery/strategy workshop, architecture design, legal/risk document, software build, integration, testing/UAT). Do NOT emit generic SDLC boilerplate like "unit test" or "demo" for non-software documents.
- Respect the fixed working-day window: the P50 critical path (longest dependency chain using duration_p50_days) MUST fit within the available working days. Parallelize genuinely independent tasks when appropriate.
- `depends_on` must be a valid acyclic DAG referencing only task_id values present in your `tasks` list.
- For every task, `duration_p80_days >= duration_p50_days > 0`."""

TASK_PLANNING_PROMPT_TEMPLATE = """Create a realistic task plan for the deliverable below within its fixed working-day window.

DELIVERABLE:
- ID: {deliverable_id}
- Name: {deliverable_name}
- Description: {deliverable_description}
- Owner: {deliverable_owner}
- Acceptance Criteria: {acceptance_criteria}
- Evidence Required: {evidence_required}
- Review Window (if stated in SOW): {review_window}
- Acceptance Mode: {acceptance_mode}

MILESTONE CONTEXT:
- Milestone ID: {milestone_id}
- Milestone Description: {milestone_description}
- Fixed Deliverable Window: {window_start} to {window_finish} ({available_days} working days available, Mon-Fri)

LINKED WORK PACKAGES / SOW ITEMS:
{context_block}

REQUIREMENTS:
1. Echo `deliverable_id` as exact string "{deliverable_id}".
2. Break the deliverable into concrete, deliverable-specific tasks (typically 3-7 tasks depending on window size and complexity).
3. If `acceptance_mode` is "per-deliverable", include appropriate client review / feedback / acceptance steps suited to this deliverable type (e.g., stakeholder walkthrough/review for advisory docs, UAT/demo for software).
4. Express dependencies strictly using local `task_id` strings (e.g., "T1", "T2") in `depends_on`. No self-links, no unknown IDs, no cycles.
5. Provide realistic `duration_p50_days` (median) and `duration_p80_days` (conservative, >= p50) in working days (fractions like 0.5 are allowed for tight windows).
6. Ensure the P50 critical path fits within {available_days:.1f} working days.
7. Include a brief 1-sentence `rationale` on each task explaining why it is needed or how the duration was estimated."""


def working_days_between(start: date, end: date) -> List[date]:
    """Return all Monday-Friday dates in [start, end] inclusive."""
    if end < start:
        return []
    days: List[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def count_working_days_inclusive(start: date, end: date) -> int:
    """Count Monday-Friday working days in [start, end] inclusive."""
    return len(working_days_between(start, end))


def offset_to_working_date(
    window_days: Sequence[date],
    offset: float,
    *,
    is_finish: bool,
    start_floor_idx: int = 0,
) -> date:
    """Map a CPM working-day offset onto a concrete Mon-Fri date within `window_days`."""
    n = len(window_days)
    if n == 0:
        raise ValueError("window_days must be non-empty")
    if not is_finish:
        idx = int(math.floor(offset + 1e-9))
        idx = max(0, min(idx, n - 1))
        return window_days[idx]
    idx = int(math.ceil(offset - 1e-9)) - 1
    idx = max(start_floor_idx, min(idx, n - 1))
    return window_days[idx]


def compute_deliverable_risk_flag(
    available_working_days: int,
    critical_path_p50_days: float,
    critical_path_p80_days: float,
) -> RiskLevel:
    """Classify per-deliverable schedule risk from P50/P80 critical path vs available window.

    Thresholds:
    - P50 exceeds window -> HIGH (also a hard convergence violation).
    - Both P50 and P80 fit -> LOW (healthy buffer).
    - P50 fits, P80 exceeds window:
        - overshoot <= max(1.0d, 25% of window) -> MEDIUM (tight).
        - overshoot >  max(1.0d, 25% of window) -> HIGH (at risk).
    """
    if critical_path_p50_days > available_working_days + 1e-6:
        return "HIGH"
    if critical_path_p80_days <= available_working_days + 1e-6:
        return "LOW"
    p80_overshoot = critical_path_p80_days - available_working_days
    medium_threshold = max(MEDIUM_RISK_MIN_DAYS, MEDIUM_RISK_WINDOW_FRACTION * available_working_days)
    if p80_overshoot <= medium_threshold + 1e-6:
        return "MEDIUM"
    return "HIGH"


def rollup_milestone_risk(deliverable_risks: Sequence[RiskLevel]) -> RiskLevel:
    """Aggregate per-deliverable risk flags into a milestone-level LOW/MEDIUM/HIGH flag.

    Worst-case rollup:
    - Any deliverable HIGH   -> Milestone HIGH
    - Any deliverable MEDIUM -> Milestone MEDIUM
    - Otherwise (or empty)   -> Milestone LOW
    """
    if any(r == "HIGH" for r in deliverable_risks):
        return "HIGH"
    if any(r == "MEDIUM" for r in deliverable_risks):
        return "MEDIUM"
    return "LOW"


def validate_task_plan_structure(
    plan: DeliverableTaskPlan,
    expected_deliverable_id: str,
) -> List[str]:
    """Validate IDs, task uniqueness, references, durations, and acyclicity BEFORE CPM.

    Reuses `_has_cycle()` from `dependency_extraction.py`.
    """
    errors: List[str] = []
    exp_id = (expected_deliverable_id or "").strip()
    got_id = (plan.deliverable_id or "").strip()
    if exp_id and got_id.lower() != exp_id.lower():
        errors.append(
            f"deliverable_id mismatch: expected '{exp_id}', got '{got_id}'."
        )

    if not plan.tasks:
        errors.append("Task plan contains no tasks.")
        return errors

    seen_ids: Set[str] = set()
    for i, task in enumerate(plan.tasks):
        tid = (task.task_id or "").strip()
        if not tid:
            errors.append(f"Task[{i}] has an empty task_id.")
        elif tid in seen_ids:
            errors.append(f"Duplicate task_id '{tid}'.")
        else:
            seen_ids.add(tid)

        if not (task.name or "").strip():
            errors.append(f"Task '{tid or i}' has an empty name.")
        if task.duration_p50_days <= 0:
            errors.append(f"Task '{tid}' has non-positive duration_p50_days ({task.duration_p50_days}).")
        if task.duration_p80_days < task.duration_p50_days:
            errors.append(
                f"Task '{tid}' has duration_p80_days ({task.duration_p80_days}) "
                f"< duration_p50_days ({task.duration_p50_days})."
            )

    # Check references and build predecessor graph for cycle detection
    edges: Dict[str, List[str]] = {}
    for task in plan.tasks:
        tid = (task.task_id or "").strip()
        if not tid:
            continue
        preds: List[str] = []
        for dep in task.depends_on:
            dep_clean = (dep or "").strip()
            if dep_clean == tid:
                errors.append(f"Task '{tid}' has a self-referencing dependency.")
                continue
            if dep_clean not in seen_ids:
                errors.append(f"Task '{tid}' depends on unknown task_id '{dep_clean}'.")
                continue
            preds.append(dep_clean)
        edges[tid] = preds

    if _has_cycle(edges):
        errors.append("Task dependency graph contains a cycle.")

    return errors


def _topological_sort(tasks: Sequence[PlannedTask]) -> List[PlannedTask]:
    """Kahn's topological sort assuming the graph has already passed cycle validation."""
    by_id = {t.task_id.strip(): t for t in tasks}
    in_degree: Dict[str, int] = {tid: 0 for tid in by_id}
    dependents: Dict[str, List[str]] = {tid: [] for tid in by_id}

    for t in tasks:
        tid = t.task_id.strip()
        seen_deps: Set[str] = set()
        for d in t.depends_on:
            dep_id = d.strip()
            if dep_id in by_id and dep_id not in seen_deps:
                seen_deps.add(dep_id)
                dependents[dep_id].append(tid)
                in_degree[tid] += 1

    queue = deque([tid for tid, deg in in_degree.items() if deg == 0])
    ordered: List[PlannedTask] = []
    while queue:
        cur = queue.popleft()
        ordered.append(by_id[cur])
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(ordered) != len(by_id):
        raise ValueError("Task dependency graph contains a cycle (unexpected after validation).")
    return ordered


def check_plan_against_window(
    plan: DeliverableTaskPlan,
    deliv_start: date,
    deliv_finish: date,
    expected_deliverable_id: str,
    *,
    deliverable_name: str = "",
    attempt: int = 1,
    max_attempts: int = 3,
) -> WindowCheckResult:
    """Validate structure/cycles first, then run deterministic CPM against [deliv_start, deliv_finish]."""
    window_days = working_days_between(deliv_start, deliv_finish)
    # Edge case: if a short SOW range falls entirely on a weekend, use the calendar span as fallback
    # so we don't divide/index into an empty list.
    effective_window_days = window_days if window_days else [deliv_start]
    available_days = len(window_days) if window_days else max(1, (deliv_finish - deliv_start).days + 1)

    structural_errors = validate_task_plan_structure(plan, expected_deliverable_id)
    if structural_errors:
        violation_msg = (
            f"STRUCTURAL/GRAPH VIOLATION (Attempt {attempt}/{max_attempts}) for {expected_deliverable_id}:\n"
            + "\n".join(f"- {err}" for err in structural_errors)
            + "\n- Action required: Fix all structural/dependency errors so `depends_on` forms a valid acyclic DAG referencing only valid task_ids in this plan."
        )
        return WindowCheckResult(
            fits_p50=False,
            fits_p80=False,
            available_working_days=available_days,
            risk_flag="HIGH",
            structural_errors=structural_errors,
            violation_message=violation_msg,
        )

    ordered = _topological_sort(plan.tasks)
    by_id = {t.task_id.strip(): t for t in ordered}
    dependents: Dict[str, List[str]] = {t.task_id.strip(): [] for t in ordered}
    for t in ordered:
        tid = t.task_id.strip()
        for d in t.depends_on:
            dep_id = d.strip()
            if dep_id in dependents:
                dependents[dep_id].append(tid)

    # Forward pass for P50 and P80
    es_p50: Dict[str, float] = {}
    ef_p50: Dict[str, float] = {}
    es_p80: Dict[str, float] = {}
    ef_p80: Dict[str, float] = {}
    for t in ordered:
        tid = t.task_id.strip()
        preds = [d.strip() for d in t.depends_on if d.strip() in ef_p50]
        s50 = max((ef_p50[p] for p in preds), default=0.0)
        s80 = max((ef_p80[p] for p in preds), default=0.0)
        es_p50[tid] = s50
        ef_p50[tid] = s50 + t.duration_p50_days
        es_p80[tid] = s80
        ef_p80[tid] = s80 + t.duration_p80_days

    cp_p50 = max(ef_p50.values())
    cp_p80 = max(ef_p80.values())

    # Backward pass for P50 to locate the exact critical path chain(s)
    lf_p50: Dict[str, float] = {}
    ls_p50: Dict[str, float] = {}
    for t in reversed(ordered):
        tid = t.task_id.strip()
        succs = dependents[tid]
        lf = min((ls_p50[s] for s in succs), default=cp_p50)
        lf_p50[tid] = lf
        ls_p50[tid] = lf - t.duration_p50_days

    crit_ids = [
        t.task_id.strip()
        for t in ordered
        if abs(ef_p50[t.task_id.strip()] - lf_p50[t.task_id.strip()]) < 1e-6
    ]

    p50_overshoot = max(0.0, round(cp_p50 - available_days, 4))
    p80_overshoot = max(0.0, round(cp_p80 - available_days, 4))
    fits_p50 = cp_p50 <= available_days + 1e-6
    fits_p80 = cp_p80 <= available_days + 1e-6
    risk_flag = compute_deliverable_risk_flag(available_days, cp_p50, cp_p80)

    if not fits_p50:
        chain_str = " -> ".join(
            f"{cid} ({by_id[cid].duration_p50_days:g}d)" for cid in crit_ids
        )
        name_part = f" ('{deliverable_name}')" if deliverable_name else ""
        violation_msg = (
            f"WINDOW FIT VIOLATION (Attempt {attempt}/{max_attempts}) for {expected_deliverable_id}{name_part}:\n"
            f"- Fixed window: {deliv_start.isoformat()} to {deliv_finish.isoformat()} ({available_days} working days available).\n"
            f"- Your P50 critical path is {cp_p50:g} working days (overshoot: +{p50_overshoot:g} days); "
            f"P80 critical path is {cp_p80:g} days.\n"
            f"- Critical path chain: {chain_str}.\n"
            f"- Action required: Revise the plan so the P50 critical path is <= {available_days:.1f} working days "
            f"while keeping tasks realistic for this deliverable. You may parallelize independent tasks, combine trivial steps, "
            f"or refine duration estimates where justified. Do not omit core work required by the acceptance criteria."
        )
        return WindowCheckResult(
            fits_p50=False,
            fits_p80=False,
            available_working_days=available_days,
            critical_path_p50_days=round(cp_p50, 4),
            critical_path_p80_days=round(cp_p80, 4),
            p50_overshoot_days=p50_overshoot,
            p80_overshoot_days=p80_overshoot,
            critical_path_task_ids=crit_ids,
            risk_flag=risk_flag,
            violation_message=violation_msg,
        )

    # Materialize concrete Mon-Fri dates strictly inside [deliv_start, deliv_finish]
    scheduled: List[ScheduledTask] = []
    n_days = len(effective_window_days)
    for t in ordered:
        tid = t.task_id.strip()
        start_idx = max(0, min(int(math.floor(es_p50[tid] + 1e-9)), n_days - 1))
        p_start = effective_window_days[start_idx]
        p_finish = offset_to_working_date(
            effective_window_days,
            ef_p50[tid],
            is_finish=True,
            start_floor_idx=start_idx,
        )
        scheduled.append(
            ScheduledTask(
                task=t,
                es_p50=round(es_p50[tid], 4),
                ef_p50=round(ef_p50[tid], 4),
                es_p80=round(es_p80[tid], 4),
                ef_p80=round(ef_p80[tid], 4),
                is_critical_p50=tid in crit_ids,
                planned_start=p_start,
                planned_finish=p_finish,
            )
        )

    return WindowCheckResult(
        fits_p50=True,
        fits_p80=fits_p80,
        available_working_days=available_days,
        critical_path_p50_days=round(cp_p50, 4),
        critical_path_p80_days=round(cp_p80, 4),
        p50_overshoot_days=0.0,
        p80_overshoot_days=p80_overshoot,
        critical_path_task_ids=crit_ids,
        risk_flag=risk_flag,
        scheduled_tasks=scheduled,
    )


def _format_acceptance_criteria(deliverable: Deliverable) -> str:
    ac = deliverable.acceptance_criteria
    if isinstance(ac, list):
        items = [str(c).strip() for c in ac if c and str(c).strip()]
        return "; ".join(items) if items else "Not specified"
    text = (str(ac).strip() if ac else "")
    return text or "Not specified"


def _build_base_prompt(
    deliverable: Deliverable,
    milestone: Milestone,
    deliv_start: date,
    deliv_finish: date,
    available_days: int,
    acceptance_mode: str,
    context_items: Optional[Sequence[str]] = None,
) -> str:
    ctx_lines = [f"- {c.strip()}" for c in (context_items or []) if c and c.strip()]
    context_block = "\n".join(ctx_lines) if ctx_lines else "None specified"
    return TASK_PLANNING_PROMPT_TEMPLATE.format(
        deliverable_id=deliverable.id,
        deliverable_name=(deliverable.name or deliverable.description or deliverable.id).strip(),
        deliverable_description=(deliverable.description or deliverable.name or "").strip(),
        deliverable_owner=(deliverable.owner or "Talent PM").strip(),
        acceptance_criteria=_format_acceptance_criteria(deliverable),
        evidence_required=(deliverable.evidence_required or "Not specified").strip(),
        review_window=(deliverable.review_window or "Not specified").strip(),
        acceptance_mode=acceptance_mode,
        milestone_id=milestone.id,
        milestone_description=(milestone.description or milestone.id).strip(),
        window_start=deliv_start.isoformat(),
        window_finish=deliv_finish.isoformat(),
        available_days=available_days,
        context_block=context_block,
    )


def _append_feedback(base_prompt: str, feedback: str) -> str:
    return (
        f"{base_prompt}\n\n"
        f"PREVIOUS ATTEMPT FAILED VALIDATION — FIX ALL ISSUES BELOW:\n"
        f"{feedback}"
    )


def plan_deliverable_tasks(
    deliverable: Deliverable,
    milestone: Milestone,
    deliv_start: Optional[date],
    deliv_finish: Optional[date],
    llm_client: Optional[ILLMClient],
    *,
    acceptance_mode: str = "per-deliverable",
    max_retries: Optional[int] = None,
    context_items: Optional[Sequence[str]] = None,
) -> DeliverableTaskPlanResult:
    """Run the propose -> validate/CPM -> retry-with-feedback convergence loop for one deliverable.

    Raises `TaskPlanningError` on missing dates, unavailable LLM client, hard LLM/schema failure,
    or retry-cap exhaustion. Never falls back to a boilerplate template.
    """
    d_name = (deliverable.name or deliverable.description or deliverable.id).strip()

    if deliv_start is None or deliv_finish is None or deliv_finish < deliv_start:
        escalation = TaskPlanEscalation(
            deliverable_id=deliverable.id,
            deliverable_name=d_name,
            milestone_id=milestone.id,
            reason="missing_dates",
            attempts=0,
            window_start=deliv_start,
            window_finish=deliv_finish,
            last_violations=["Deliverable window start/finish dates are missing or inverted."],
            recommended_actions=[
                f"Confirm planned start and finish dates for milestone {milestone.id}",
                "Re-run Schedule generation once milestone dates are populated",
            ],
        )
        raise TaskPlanningError([escalation])

    available_days = count_working_days_inclusive(deliv_start, deliv_finish)
    if available_days == 0:
        available_days = max(1, (deliv_finish - deliv_start).days + 1)

    if llm_client is None or not hasattr(llm_client, "generate_structured"):
        escalation = TaskPlanEscalation(
            deliverable_id=deliverable.id,
            deliverable_name=d_name,
            milestone_id=milestone.id,
            reason="llm_unavailable",
            attempts=0,
            available_working_days=available_days,
            window_start=deliv_start,
            window_finish=deliv_finish,
            last_violations=["No LLM client capable of generate_structured() was provided."],
            recommended_actions=[
                "Configure an LLM provider (ANTHROPIC_API_KEY or OPENAI_API_KEY)",
                "Re-run Schedule generation (fallback templates are disabled under SCH-07)",
            ],
        )
        raise TaskPlanningError([escalation])

    retries_limit = config.max_task_planning_retries if max_retries is None else max(0, int(max_retries))
    max_attempts = retries_limit + 1
    base_prompt = _build_base_prompt(
        deliverable=deliverable,
        milestone=milestone,
        deliv_start=deliv_start,
        deliv_finish=deliv_finish,
        available_days=available_days,
        acceptance_mode=acceptance_mode,
        context_items=context_items,
    )

    last_feedback: Optional[str] = None
    last_reason: Literal["llm_error", "schema_invalid", "window_infeasible"] = "window_infeasible"
    last_violations: List[str] = []
    last_p50: Optional[float] = None
    last_p80: Optional[float] = None

    for attempt in range(1, max_attempts + 1):
        prompt = base_prompt if last_feedback is None else _append_feedback(base_prompt, last_feedback)
        logger.info(
            "SCH-07 task planning attempt %d/%d for %s (%s, window=%d wd)",
            attempt,
            max_attempts,
            deliverable.id,
            milestone.id,
            available_days,
        )
        try:
            raw_plan = llm_client.generate_structured(
                prompt=prompt,
                schema=DeliverableTaskPlan,
                system_prompt=TASK_PLANNING_SYSTEM_PROMPT,
            )
        except Exception as exc:  # noqa: BLE001
            last_reason = "llm_error"
            err_msg = f"{type(exc).__name__}: {exc}"
            last_violations = [err_msg]
            last_feedback = (
                f"LLM/SCHEMA ERROR (Attempt {attempt}/{max_attempts}): {err_msg}\n"
                f"Return a valid DeliverableTaskPlan JSON matching the schema with P50 critical path <= {available_days:.1f} working days."
            )
            logger.warning(
                "SCH-07 task planning attempt %d/%d failed for %s: %s",
                attempt,
                max_attempts,
                deliverable.id,
                err_msg,
            )
            continue

        if not isinstance(raw_plan, DeliverableTaskPlan):
            last_reason = "schema_invalid"
            err_msg = f"Expected DeliverableTaskPlan, received {type(raw_plan).__name__}."
            last_violations = [err_msg]
            last_feedback = f"SCHEMA ERROR (Attempt {attempt}/{max_attempts}): {err_msg}"
            continue

        check = check_plan_against_window(
            plan=raw_plan,
            deliv_start=deliv_start,
            deliv_finish=deliv_finish,
            expected_deliverable_id=deliverable.id,
            deliverable_name=d_name,
            attempt=attempt,
            max_attempts=max_attempts,
        )
        last_p50 = check.critical_path_p50_days if not check.structural_errors else last_p50
        last_p80 = check.critical_path_p80_days if not check.structural_errors else last_p80

        if check.fits_p50 and not check.structural_errors:
            provider_info = getattr(llm_client, "last_provider_info", None) or {}
            provider_used = provider_info.get("provider") or getattr(llm_client, "primary_provider", None)
            provider_matches_default = provider_info.get("matches_default")
            provider_selection = provider_info.get("selection")
            logger.info(
                "SCH-07 converged for %s in %d/%d attempt(s): %d tasks, P50=%.1fd, P80=%.1fd, window=%dd, risk=%s "
                "(provider=%s, matches_default=%s, selection=%s)",
                deliverable.id,
                attempt,
                max_attempts,
                len(raw_plan.tasks),
                check.critical_path_p50_days,
                check.critical_path_p80_days,
                check.available_working_days,
                check.risk_flag,
                provider_used,
                provider_matches_default,
                provider_selection,
            )
            return DeliverableTaskPlanResult(
                deliverable_id=deliverable.id,
                plan=raw_plan,
                check=check,
                attempts=attempt,
                provider_used=provider_used,
                provider_matches_default=provider_matches_default,
                provider_selection=provider_selection,
            )

        if check.structural_errors:
            last_reason = "schema_invalid"
            last_violations = list(check.structural_errors)
        else:
            last_reason = "window_infeasible"
            chain = " -> ".join(check.critical_path_task_ids)
            last_violations = [
                f"P50 critical path {check.critical_path_p50_days:g}d exceeds {check.available_working_days}d window "
                f"(+{check.p50_overshoot_days:g}d over) along {chain}"
            ]
        last_feedback = check.violation_message
        logger.warning(
            "SCH-07 attempt %d/%d rejected for %s: %s",
            attempt,
            max_attempts,
            deliverable.id,
            "; ".join(last_violations),
        )

    # Retry cap exhausted — fail closed with actionable diagnostics (NO fallback template).
    recommended_actions = [
        f"Extend the {milestone.id} deliverable window ({deliv_start.isoformat()} to {deliv_finish.isoformat()})",
        f"Split or narrow the scope of {deliverable.id}",
        "Add staffing/parallelism assumptions or clarify constraints in the baseline",
    ]
    if last_reason in ("llm_error", "schema_invalid"):
        recommended_actions.insert(0, "Inspect LLM provider logs and retry Schedule generation")

    escalation = TaskPlanEscalation(
        deliverable_id=deliverable.id,
        deliverable_name=d_name,
        milestone_id=milestone.id,
        reason=last_reason,
        attempts=max_attempts,
        available_working_days=available_days,
        window_start=deliv_start,
        window_finish=deliv_finish,
        last_p50_days=last_p50,
        last_p80_days=last_p80,
        last_violations=last_violations,
        recommended_actions=recommended_actions,
    )
    raise TaskPlanningError([escalation])
