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
import re
from collections import deque
from datetime import date, timedelta
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field, model_validator

from src.config import config
from src.core.interfaces import ILLMClient
from src.core.models import Deliverable, Milestone
from src.generators.deck_numeric_facts import extract_day_mentions
from src.generators.pmo_workbook.dependency_extraction import _has_cycle

logger = logging.getLogger(__name__)

RiskLevel = Literal["LOW", "MEDIUM", "HIGH"]

# Concrete P80-overshoot threshold separating MEDIUM (tight) from HIGH (at risk):
# MEDIUM when P80 overshoot <= max(1.0 working day, 25% of available window).
MEDIUM_RISK_MIN_DAYS = 1.0
MEDIUM_RISK_WINDOW_FRACTION = 0.25


UNASSIGNED_OWNER_PLACEHOLDER = "[UNASSIGNED - TO BE CONFIRMED]"
OVERSIGHT_ONLY_ROLES: Tuple[str, ...] = (
    "PMO Lead",
    "Delivery Manager",
)
DEFAULT_STAFFED_ROSTER_ROLES: Tuple[str, ...] = (
    "PMO Lead",
    "Delivery Manager",
    "Talent PM",
)
DEFAULT_EXECUTION_TASK_ROSTER_ROLES: Tuple[str, ...] = tuple(
    r for r in DEFAULT_STAFFED_ROSTER_ROLES if r not in OVERSIGHT_ONLY_ROLES
)


def build_staffed_roster(
    charter: Optional[Any] = None,
    *,
    allowed_roles: Optional[Sequence[str]] = None,
) -> Tuple[List[str], str]:
    """Build the execution-capable staffed roster roles list and prompt block from baseline.charter.

    Excludes oversight-only roles (PMO Lead, Delivery Manager) so they never own execution tasks.
    """
    oversight_lower = {r.lower() for r in OVERSIGHT_ONLY_ROLES}
    if allowed_roles is not None:
        cleaned = [
            r.strip()
            for r in allowed_roles
            if r and r.strip() and r.strip().lower() not in oversight_lower
        ]
        roles = cleaned or list(DEFAULT_EXECUTION_TASK_ROSTER_ROLES)
    else:
        roles = list(DEFAULT_EXECUTION_TASK_ROSTER_ROLES)

    role_attr_map = {
        "pmo lead": "pmo_lead",
        "delivery manager": "delivery_manager",
        "talent pm": "talent_pm",
    }
    lines: List[str] = []
    for role in roles:
        attr = role_attr_map.get(role.lower())
        person = ""
        if charter is not None and attr:
            raw = getattr(charter, attr, None)
            if raw and str(raw).strip():
                person = str(raw).strip()
        if person:
            lines.append(f"- {role} ({person})")
        else:
            lines.append(f"- {role}")
    return roles, "\n".join(lines)


class PlannedTask(BaseModel):
    """A single LLM-planned Level 4 WBS task with P50/P80 working-day durations (no dates)."""

    task_id: str = Field(
        description="Short local identifier unique within this deliverable, e.g. 'T1', 'T2'."
    )
    name: str = Field(
        description="Concise action-oriented task name tailored specifically to this deliverable."
    )
    owner_role: str = Field(
        description=(
            "Execution-capable staffed role responsible for performing this task "
            "(e.g. 'Talent PM'), or '[UNASSIGNED - TO BE CONFIRMED]' if no execution-capable "
            "staffed role fits. Never assign oversight-only roles ('PMO Lead', 'Delivery Manager') "
            "or invent specialist titles not on the staffed execution roster."
        )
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


class TaskPlanCritiqueResult(BaseModel):
    """Structured LLM critique evaluating whether a converged task plan is genuinely deliverable-specific (SCH-10)."""

    passed: bool = Field(
        description="True only when all 4 specificity criteria pass without substantive issues."
    )
    summary: str = Field(
        description="Concise 1-sentence verdict on the plan's specificity and fit for this deliverable."
    )
    entity_anchoring_ok: bool = Field(
        description="True if tasks reference the deliverable's actual domain content (not just echoing its title/name)."
    )
    work_type_fit_ok: bool = Field(
        description="True if tasks match the deliverable's actual work type without inappropriate boilerplate (e.g. 'unit test'/'demo' on non-software deliverables)."
    )
    acceptance_evidence_ok: bool = Field(
        description="True if tasks plausibly produce and internally verify what acceptance_criteria and evidence_required call for."
    )
    rationale_quality_ok: bool = Field(
        description="True if present task rationales explain deliverable-specific reasoning rather than generic boilerplate restating the task name."
    )
    findings: List[str] = Field(
        default_factory=list,
        description="Specific, actionable findings to fix when passed=False (empty when passed=True).",
    )

    def format_feedback(self) -> str:
        lines: List[str] = []
        if self.summary and self.summary.strip():
            lines.append(f"- Critique summary: {self.summary.strip()}")
        for f in self.findings:
            if f and f.strip():
                lines.append(f"- {f.strip()}")
        if not self.findings:
            failed_dims = []
            if not self.entity_anchoring_ok:
                failed_dims.append("entity/keyword anchoring")
            if not self.work_type_fit_ok:
                failed_dims.append("work-type fit / boilerplate")
            if not self.acceptance_evidence_ok:
                failed_dims.append("acceptance-criteria / evidence coverage")
            if not self.rationale_quality_ok:
                failed_dims.append("rationale specificity")
            if failed_dims:
                lines.append(
                    f"- Address specificity issues in: {', '.join(failed_dims)}."
                )
        return "\n".join(lines)


class TaskPlanEscalation(BaseModel):
    """Actionable diagnostic record emitted when a deliverable's task plan fails to converge or triggers a quality signal."""

    deliverable_id: str
    deliverable_name: str
    milestone_id: str
    reason: Literal[
        "llm_unavailable",
        "llm_error",
        "schema_invalid",
        "window_infeasible",
        "missing_dates",
        "critique_exhausted",
    ]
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
    critique_result: Optional[TaskPlanCritiqueResult] = None
    critique_attempts: int = 0
    critique_escalations: List[TaskPlanEscalation] = Field(default_factory=list)
    critique_notes: List[str] = Field(default_factory=list)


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
- NEVER include the client review, acceptance, or sign-off period as a task inside the plan — the client review window is a downstream activity that runs AFTER submission. The plan must cover ONLY the work required to produce, internally verify, and submit the deliverable for review (do NOT count client review/acceptance days inside your P50/P80 critical path).
- Assign every task's `owner_role` STRICTLY to one of the execution-capable staffed roster roles provided in the prompt (e.g., 'Talent PM'), or to `[UNASSIGNED - TO BE CONFIRMED]` if no execution-capable staffed role fits the task. NEVER assign oversight-only roles ('PMO Lead', 'Delivery Manager') to execution tasks, and NEVER invent specialist titles that are not on the staffed roster.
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
- Review Window (informational only — downstream after submission, do NOT include as a task): {review_window}
- Acceptance Mode: {acceptance_mode}

MILESTONE CONTEXT:
- Milestone ID: {milestone_id}
- Milestone Description: {milestone_description}
- Fixed Deliverable Window: {window_start} to {window_finish} ({available_days} working days available, Mon-Fri)

STAFFED ROSTER (ONLY allowed `owner_role` values for execution tasks; oversight-only roles PMO Lead and Delivery Manager are excluded):
{staffed_roster_block}
- {unassigned_placeholder} (use when no execution-capable staffed role above fits)

LINKED WORK PACKAGES / SOW ITEMS:
{context_block}

REQUIREMENTS:
1. Echo `deliverable_id` as exact string "{deliverable_id}".
2. Break the deliverable into concrete, deliverable-specific tasks (typically 3-7 tasks depending on window size and complexity).
3. Stop the plan at submission / readiness handover for client review (e.g., compile evidence pack and submit completion notice). Do NOT include the downstream client review, formal acceptance, or sign-off window as a task inside this plan, regardless of `acceptance_mode`.
4. Express dependencies strictly using local `task_id` strings (e.g., "T1", "T2") in `depends_on`. No self-links, no unknown IDs, no cycles.
5. Provide realistic `duration_p50_days` (median) and `duration_p80_days` (conservative, >= p50) in working days (fractions like 0.5 are allowed for tight windows).
6. Ensure the P50 critical path fits within {available_days:.1f} working days.
7. Include a brief 1-sentence `rationale` on each task explaining why it is needed or how the duration was estimated.
8. Set every task's `owner_role` to an exact role name from the STAFFED ROSTER above ({allowed_roles_str}), or to "{unassigned_placeholder}" if no execution-capable staffed role fits. NEVER assign oversight-only roles (PMO Lead, Delivery Manager) or invent other titles."""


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


_REVIEW_WINDOW_TASK_RE = re.compile(
    r"\b(?:client\s+review|review\s+window|acceptance\s+review|milestone\s+acceptance|"
    r"sign[-\s]?off|written\s+acceptance|formal\s+acceptance|formal\s+review|"
    r"client\s+acceptance|acceptance\s+sign[-\s]?off)\b",
    re.IGNORECASE,
)

_OUTSIDE_REVIEW_NOTE_RE = re.compile(
    r"\b(?:outside|beyond|downstream|after\s+(?:this\s+plan|submission)|excluded|"
    r"not\s+included|unrelated\s+to|separate\s+from|runs\s+under)\b",
    re.IGNORECASE,
)


def parse_review_window_days(review_window: Optional[str]) -> Optional[int]:
    """Parse business-day count from deliverable.review_window using shared deck_numeric_facts helper."""
    if not review_window:
        return None
    mentions = extract_day_mentions(review_window)
    if not mentions:
        return None
    days = mentions[0]
    return days if days > 0 else None


def find_review_window_violations(
    plan: DeliverableTaskPlan,
    review_window: Optional[str],
) -> List[str]:
    """Flag tasks that embed the downstream client review/acceptance window inside the plan.

    A task is flagged when its name or rationale references client review / acceptance / sign-off
    (ignoring rationales that explicitly note the review runs outside/downstream of the plan)
    AND its P50 or P80 duration is close to the deliverable's stated review_window day count
    (within max(1.0d, 20% of review_window)).
    """
    review_days = parse_review_window_days(review_window)
    if review_days is None:
        return []
    tol = max(1.0, review_days * 0.2)
    errors: List[str] = []
    for task in plan.tasks:
        tid = (task.task_id or "").strip()
        name_text = task.name or ""
        rat_text = task.rationale or ""
        name_hit = bool(_REVIEW_WINDOW_TASK_RE.search(name_text))
        rat_hit = bool(_REVIEW_WINDOW_TASK_RE.search(rat_text)) and not _OUTSIDE_REVIEW_NOTE_RE.search(rat_text)
        if not (name_hit or rat_hit):
            continue
        near_p50 = abs(task.duration_p50_days - review_days) <= tol
        near_p80 = abs(task.duration_p80_days - review_days) <= tol
        if near_p50 or near_p80:
            errors.append(
                f"REVIEW WINDOW VIOLATION: Task '{tid}' ('{task.name}') appears to embed the downstream "
                f"{review_days}-business-day client review/acceptance window inside the deliverable plan "
                f"(P50={task.duration_p50_days:g}d, P80={task.duration_p80_days:g}d vs review_window={review_days}d). "
                f"Remove the client review/acceptance/sign-off period from this plan — stop at production, "
                f"internal verification, and submission/evidence handover."
            )
    return errors


def find_owner_role_violations(
    plan: DeliverableTaskPlan,
    allowed_owner_roles: Optional[Sequence[str]],
) -> List[str]:
    """Flag any task whose owner_role is oversight-only or not in the execution-capable staffed roster.

    The canonical unassigned placeholder ('[UNASSIGNED - TO BE CONFIRMED]') is explicitly allowed
    as the escape hatch when no execution-capable staffed role fits a task.
    """
    if not allowed_owner_roles:
        return []
    oversight_lower = {r.lower() for r in OVERSIGHT_ONLY_ROLES}
    allowed_list = [
        r.strip()
        for r in allowed_owner_roles
        if r and r.strip() and r.strip().lower() not in oversight_lower
    ]
    if not allowed_list:
        return []
    allowed_lower = {r.lower() for r in allowed_list}
    allowed_lower.add(UNASSIGNED_OWNER_PLACEHOLDER.lower())
    allowed_display = ", ".join(allowed_list)
    errors: List[str] = []
    for task in plan.tasks:
        tid = (task.task_id or "").strip()
        role = (task.owner_role or "").strip()
        role_l = role.lower()
        if role_l in oversight_lower:
            errors.append(
                f"OWNER ROLE VIOLATION: Task '{tid}' ('{task.name}') assigns oversight-only role "
                f"owner_role='{role}', which must never own execution tasks. Use ONLY one of: "
                f"{allowed_display}, or '{UNASSIGNED_OWNER_PLACEHOLDER}'."
            )
        elif role_l not in allowed_lower:
            errors.append(
                f"OWNER ROLE VIOLATION: Task '{tid}' ('{task.name}') assigns owner_role='{role}', "
                f"which is not on the execution-capable staffed roster. Use ONLY one of: "
                f"{allowed_display}, or '{UNASSIGNED_OWNER_PLACEHOLDER}'."
            )
    return errors


def validate_task_plan_structure(
    plan: DeliverableTaskPlan,
    expected_deliverable_id: str,
    *,
    review_window: Optional[str] = None,
    allowed_owner_roles: Optional[Sequence[str]] = None,
) -> List[str]:
    """Validate IDs, task uniqueness, references, durations, acyclicity, and review-window exclusion BEFORE CPM.

    Reuses `_has_cycle()` from `dependency_extraction.py` and `extract_day_mentions()` from `deck_numeric_facts.py`.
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

    if review_window:
        errors.extend(find_review_window_violations(plan, review_window))

    if allowed_owner_roles:
        errors.extend(find_owner_role_violations(plan, allowed_owner_roles))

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
    review_window: Optional[str] = None,
    allowed_owner_roles: Optional[Sequence[str]] = None,
    attempt: int = 1,
    max_attempts: int = 3,
) -> WindowCheckResult:
    """Validate structure/cycles/review-window/owner-roster first, then run deterministic CPM against [deliv_start, deliv_finish]."""
    window_days = working_days_between(deliv_start, deliv_finish)
    # Edge case: if a short SOW range falls entirely on a weekend, use the calendar span as fallback
    # so we don't divide/index into an empty list.
    effective_window_days = window_days if window_days else [deliv_start]
    available_days = len(window_days) if window_days else max(1, (deliv_finish - deliv_start).days + 1)

    structural_errors = validate_task_plan_structure(
        plan,
        expected_deliverable_id,
        review_window=review_window,
        allowed_owner_roles=allowed_owner_roles,
    )
    if structural_errors:
        has_review_violation = any("REVIEW WINDOW VIOLATION" in e for e in structural_errors)
        has_owner_violation = any("OWNER ROLE VIOLATION" in e for e in structural_errors)
        hints: List[str] = []
        if has_review_violation:
            hints.append(
                "Remove any task that embeds the downstream client review/acceptance/sign-off window "
                "(stop at production, internal verification, and submission/evidence handover)."
            )
        if has_owner_violation and allowed_owner_roles:
            hints.append(
                "Set every task's `owner_role` strictly to one of the staffed roster roles: "
                + ", ".join(r.strip() for r in allowed_owner_roles if r and r.strip())
                + "."
            )
        hints.append(
            "Ensure `depends_on` forms a valid acyclic DAG referencing only valid task_ids in this plan."
        )
        action_hint = " ".join(hints)
        violation_msg = (
            f"STRUCTURAL/GRAPH VIOLATION (Attempt {attempt}/{max_attempts}) for {expected_deliverable_id}:\n"
            + "\n".join(f"- {err}" for err in structural_errors)
            + f"\n- Action required: {action_hint}"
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
    *,
    allowed_owner_roles: Optional[Sequence[str]] = None,
    staffed_roster_block: Optional[str] = None,
) -> str:
    ctx_lines = [f"- {c.strip()}" for c in (context_items or []) if c and c.strip()]
    context_block = "\n".join(ctx_lines) if ctx_lines else "None specified"
    roles_list, default_block = build_staffed_roster(allowed_roles=allowed_owner_roles)
    roster_block = (staffed_roster_block or "").strip() or default_block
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
        staffed_roster_block=roster_block,
        allowed_roles_str=", ".join(roles_list),
        unassigned_placeholder=UNASSIGNED_OWNER_PLACEHOLDER,
        context_block=context_block,
    )


TASK_PLAN_CRITIQUE_SYSTEM_PROMPT = """You are a senior PMO Quality Reviewer auditing a Level 4 WBS task plan for deliverable specificity (SCH-10).
Evaluate the converged task plan against ONLY these 4 criteria:
1. Entity/keyword anchoring (`entity_anchoring_ok`): Does the plan reference the deliverable's actual domain content (description, acceptance criteria, linked SOW items/work packages), rather than only echoing its name or using interchangeable generic steps?
2. Work-type-mismatch / boilerplate detection (`work_type_fit_ok`): Are tasks free of generic SDLC boilerplate (such as "unit test", "code review", "PR", "demo", "deploy") on non-software/advisory/documentation deliverables, and does the task breakdown match the deliverable's actual work type?
3. Acceptance-criteria / evidence coverage mapping (`acceptance_evidence_ok`): Do the tasks plausibly produce and internally verify what `acceptance_criteria` and `evidence_required` call for?
4. Rationale non-genericness (`rationale_quality_ok`): Where `rationale` is present, does it state something specific to this deliverable (risk, dependency, constraint, acceptance criterion, data/environment detail) rather than generic boilerplate restating the task name?

RULES:
- Return `passed=True` when the plan is substantively tailored and satisfies all 4 criteria. Do NOT nitpick style, task count, or minor phrasing preferences.
- Return `passed=False` ONLY for real genericness, boilerplate, mismatch, or coverage gaps, and provide concrete, actionable `findings` naming the task_id(s) and what to change.
- Remember: the downstream client review/acceptance window is intentionally excluded from the plan — do NOT penalize a plan for stopping at submission/evidence handover."""

TASK_PLAN_CRITIQUE_PROMPT_TEMPLATE = """Audit this converged task plan for deliverable specificity.

DELIVERABLE:
- ID: {deliverable_id}
- Name: {deliverable_name}
- Description: {deliverable_description}
- Owner: {deliverable_owner}
- Acceptance Criteria: {acceptance_criteria}
- Evidence Required: {evidence_required}

LINKED SOW ITEMS / WORK PACKAGES (context only):
{context_block}

PROPOSED TASK PLAN:
{tasks_block}

Return a `TaskPlanCritiqueResult` JSON evaluating all 4 criteria."""


_GENERIC_TASK_NAME_RE = re.compile(
    r"^\s*(?:do\s+work|execute\s+(?:project\s+)?tasks?|work\s+on\s+deliverable|"
    r"complete\s+(?:the\s+)?deliverable|finalize\s+deliverable|review\s+work|"
    r"generic\s+step|tbd|placeholder|todo|step\s+\d+)\s*\.?\s*$",
    re.IGNORECASE,
)

_NON_SOFTWARE_DELIVERABLE_RE = re.compile(
    r"\b(?:training\s+materials?|user\s+documentation|documentation|runbook|handbook|"
    r"strategy|roadmap|assessment\s+report|executive\s+deck|presentation|governance|"
    r"policy|charter|register|risk\s+log|communication\s+plan|advisory)\b",
    re.IGNORECASE,
)

_SOFTWARE_DELIVERABLE_RE = re.compile(
    r"\b(?:api|service|microservice|endpoint|frontend|backend|ui|component|app|"
    r"application|pipeline|etl|migration|script|code|software|integration|auth|"
    r"authentication|database|schema|infrastructure|terraform|ci/cd|platform)\b",
    re.IGNORECASE,
)

_SDLC_BOILERPLATE_TASK_RE = re.compile(
    r"\b(?:unit\s+tests?|pull\s+request|code\s+review|pr\s+merge|merge\s+pr|"
    r"sprint\s+demo|compile\s+code|branch\s+merge)\b",
    re.IGNORECASE,
)


def find_generic_boilerplate_violations(
    plan: DeliverableTaskPlan,
    deliverable: Deliverable,
) -> List[str]:
    """Free deterministic pre-check flagging blatantly generic names or SDLC boilerplate on non-software deliverables."""
    findings: List[str] = []
    deliv_text = f"{deliverable.name or ''} {deliverable.description or ''}"
    is_non_software = bool(_NON_SOFTWARE_DELIVERABLE_RE.search(deliv_text)) and not bool(
        _SOFTWARE_DELIVERABLE_RE.search(deliv_text)
    )
    for task in plan.tasks:
        tid = (task.task_id or "").strip()
        name = (task.name or "").strip()
        if name and _GENERIC_TASK_NAME_RE.match(name):
            findings.append(
                f"GENERIC TASK NAME: Task '{tid}' ('{name}') is interchangeable boilerplate. "
                f"Rename it to describe concrete work specific to {deliverable.id}."
            )
        if is_non_software and name and _SDLC_BOILERPLATE_TASK_RE.search(name):
            findings.append(
                f"WORK-TYPE MISMATCH: Task '{tid}' ('{name}') uses software-SDLC boilerplate "
                f"for non-software deliverable {deliverable.id} ('{deliverable.name or deliverable.id}')."
            )
    return findings


def _format_tasks_for_critique(plan: DeliverableTaskPlan) -> str:
    lines: List[str] = []
    for t in plan.tasks:
        deps = ", ".join(t.depends_on) if t.depends_on else "none"
        rat = (t.rationale or "").strip() or "(none)"
        lines.append(
            f"- {t.task_id} [{t.owner_role}] (P50={t.duration_p50_days:g}d, P80={t.duration_p80_days:g}d, deps={deps}): "
            f"{t.name}\n  Rationale: {rat}"
        )
    return "\n".join(lines)


def _critique_task_plan(
    *,
    plan: DeliverableTaskPlan,
    deliverable: Deliverable,
    llm_client: ILLMClient,
    context_items: Optional[Sequence[str]] = None,
) -> Optional[TaskPlanCritiqueResult]:
    """Run a single structured LLM critique call evaluating SCH-10's 4-point specificity criteria."""
    ctx_lines = [f"- {c.strip()}" for c in (context_items or []) if c and c.strip()]
    context_block = "\n".join(ctx_lines) if ctx_lines else "None specified"
    prompt = TASK_PLAN_CRITIQUE_PROMPT_TEMPLATE.format(
        deliverable_id=deliverable.id,
        deliverable_name=(deliverable.name or deliverable.description or deliverable.id).strip(),
        deliverable_description=(deliverable.description or deliverable.name or "").strip(),
        deliverable_owner=(deliverable.owner or "Talent PM").strip(),
        acceptance_criteria=_format_acceptance_criteria(deliverable),
        evidence_required=(deliverable.evidence_required or "Not specified").strip(),
        context_block=context_block,
        tasks_block=_format_tasks_for_critique(plan),
    )
    try:
        result = llm_client.generate_structured(
            prompt=prompt,
            schema=TaskPlanCritiqueResult,
            system_prompt=TASK_PLAN_CRITIQUE_SYSTEM_PROMPT,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "SCH-10 task-plan critique call failed for %s (proceeding without critique): %s: %s",
            deliverable.id,
            type(exc).__name__,
            exc,
        )
        return None
    if not isinstance(result, TaskPlanCritiqueResult):
        logger.warning(
            "SCH-10 task-plan critique returned unexpected type %s for %s (proceeding without critique).",
            type(result).__name__,
            deliverable.id,
        )
        return None
    return result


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
    max_critique_retries: Optional[int] = None,
    context_items: Optional[Sequence[str]] = None,
    allowed_owner_roles: Optional[Sequence[str]] = None,
    staffed_roster_block: Optional[str] = None,
) -> DeliverableTaskPlanResult:
    """Run the propose -> validate/CPM -> post-convergence critique -> retry-with-feedback loop for one deliverable.

    Raises `TaskPlanningError` on missing dates, unavailable LLM client, hard LLM/schema failure,
    or structural/window retry-cap exhaustion. Critique-retry exhaustion escalates non-blockingly
    via `critique_escalations`/`critique_notes` and proceeds with the last converged candidate.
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
    critique_retries_limit = (
        config.max_task_plan_critique_retries
        if max_critique_retries is None
        else max(0, int(max_critique_retries))
    )
    effective_roles, effective_roster_block = build_staffed_roster(allowed_roles=allowed_owner_roles)
    if staffed_roster_block and staffed_roster_block.strip():
        effective_roster_block = staffed_roster_block.strip()
    base_prompt = _build_base_prompt(
        deliverable=deliverable,
        milestone=milestone,
        deliv_start=deliv_start,
        deliv_finish=deliv_finish,
        available_days=available_days,
        acceptance_mode=acceptance_mode,
        context_items=context_items,
        allowed_owner_roles=effective_roles,
        staffed_roster_block=effective_roster_block,
    )

    last_feedback: Optional[str] = None
    last_reason: Literal["llm_error", "schema_invalid", "window_infeasible"] = "window_infeasible"
    last_violations: List[str] = []
    last_p50: Optional[float] = None
    last_p80: Optional[float] = None

    attempt = 0
    attempt_limit = max_attempts
    critique_attempts = 0
    critique_retries_used = 0
    last_critique_result: Optional[TaskPlanCritiqueResult] = None
    last_critique_findings: List[str] = []
    last_converged_plan: Optional[DeliverableTaskPlan] = None
    last_converged_check: Optional[WindowCheckResult] = None
    last_converged_attempt: int = 0

    while attempt < attempt_limit:
        attempt += 1
        prompt = base_prompt if last_feedback is None else _append_feedback(base_prompt, last_feedback)
        logger.info(
            "SCH-07 task planning attempt %d/%d for %s (%s, window=%d wd)",
            attempt,
            attempt_limit,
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
                f"LLM/SCHEMA ERROR (Attempt {attempt}/{attempt_limit}): {err_msg}\n"
                f"Return a valid DeliverableTaskPlan JSON matching the schema with P50 critical path <= {available_days:.1f} working days."
            )
            logger.warning(
                "SCH-07 task planning attempt %d/%d failed for %s: %s",
                attempt,
                attempt_limit,
                deliverable.id,
                err_msg,
            )
            continue

        if not isinstance(raw_plan, DeliverableTaskPlan):
            last_reason = "schema_invalid"
            err_msg = f"Expected DeliverableTaskPlan, received {type(raw_plan).__name__}."
            last_violations = [err_msg]
            last_feedback = f"SCHEMA ERROR (Attempt {attempt}/{attempt_limit}): {err_msg}"
            continue

        check = check_plan_against_window(
            plan=raw_plan,
            deliv_start=deliv_start,
            deliv_finish=deliv_finish,
            expected_deliverable_id=deliverable.id,
            deliverable_name=d_name,
            review_window=deliverable.review_window,
            allowed_owner_roles=effective_roles if allowed_owner_roles is not None else None,
            attempt=attempt,
            max_attempts=attempt_limit,
        )
        last_p50 = check.critical_path_p50_days if not check.structural_errors else last_p50
        last_p80 = check.critical_path_p80_days if not check.structural_errors else last_p80

        if check.fits_p50 and not check.structural_errors:
            last_converged_plan = raw_plan
            last_converged_check = check
            last_converged_attempt = attempt

            provider_info = getattr(llm_client, "last_provider_info", None) or {}
            provider_used = provider_info.get("provider") or getattr(llm_client, "primary_provider", None)
            provider_matches_default = provider_info.get("matches_default")
            provider_selection = provider_info.get("selection")

            # SCH-10: free deterministic boilerplate pre-check + post-convergence LLM critique
            det_findings = find_generic_boilerplate_violations(raw_plan, deliverable)
            critique_result = _critique_task_plan(
                plan=raw_plan,
                deliverable=deliverable,
                llm_client=llm_client,
                context_items=context_items,
            )
            if critique_result is not None:
                critique_attempts += 1
                last_critique_result = critique_result

            critique_failed = bool(det_findings) or (
                critique_result is not None and not critique_result.passed
            )
            if not critique_failed:
                logger.info(
                    "SCH-07 converged for %s in %d/%d attempt(s) (critique_attempts=%d, passed): %d tasks, "
                    "P50=%.1fd, P80=%.1fd, window=%dd, risk=%s (provider=%s, matches_default=%s, selection=%s)",
                    deliverable.id,
                    attempt,
                    attempt_limit,
                    critique_attempts,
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
                    critique_result=critique_result,
                    critique_attempts=critique_attempts,
                )

            # Collect actionable critique feedback
            combined_findings = list(det_findings)
            if critique_result is not None and not critique_result.passed:
                if critique_result.findings:
                    combined_findings.extend(f.strip() for f in critique_result.findings if f and f.strip())
                else:
                    combined_findings.append(critique_result.summary.strip())
            last_critique_findings = combined_findings

            if critique_retries_used < critique_retries_limit:
                critique_retries_used += 1
                attempt_limit = max(attempt_limit, attempt + 1)
                feedback_lines = [f"- {f}" for f in combined_findings]
                if critique_result is not None and not critique_result.passed and critique_result.summary:
                    feedback_lines.insert(0, f"- Critique summary: {critique_result.summary.strip()}")
                last_feedback = (
                    f"SPECIFICITY/QUALITY CRITIQUE FAILED (Critique retry {critique_retries_used}/{critique_retries_limit}) "
                    f"for {deliverable.id}:\n"
                    + "\n".join(feedback_lines)
                    + "\n- Action required: Revise tasks and rationales to be specifically anchored to this deliverable's "
                    f"domain content, work type, acceptance criteria, and evidence requirements while keeping the P50 critical path "
                    f"<= {available_days:.1f} working days."
                )
                logger.warning(
                    "SCH-10 critique rejected %s on attempt %d (retrying %d/%d): %s",
                    deliverable.id,
                    attempt,
                    critique_retries_used,
                    critique_retries_limit,
                    "; ".join(combined_findings),
                )
                continue

            # Critique retry budget exhausted — escalate non-blockingly and proceed with this converged plan.
            esc = TaskPlanEscalation(
                deliverable_id=deliverable.id,
                deliverable_name=d_name,
                milestone_id=milestone.id,
                reason="critique_exhausted",
                attempts=attempt,
                available_working_days=available_days,
                window_start=deliv_start,
                window_finish=deliv_finish,
                last_p50_days=check.critical_path_p50_days,
                last_p80_days=check.critical_path_p80_days,
                last_violations=combined_findings,
                recommended_actions=[
                    f"Review tasks for {deliverable.id} in Fact Review for specificity and acceptance-criteria coverage",
                    "Refine deliverable description, acceptance criteria, or evidence requirements if overly generic",
                ],
            )
            esc_note = esc.format_note()
            logger.warning(
                "SCH-10 critique budget exhausted for %s after %d critique attempt(s); proceeding with last converged plan. %s",
                deliverable.id,
                critique_attempts,
                esc_note,
            )
            return DeliverableTaskPlanResult(
                deliverable_id=deliverable.id,
                plan=raw_plan,
                check=check,
                attempts=attempt,
                provider_used=provider_used,
                provider_matches_default=provider_matches_default,
                provider_selection=provider_selection,
                critique_result=critique_result,
                critique_attempts=critique_attempts,
                critique_escalations=[esc],
                critique_notes=[esc_note],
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
            attempt_limit,
            deliverable.id,
            "; ".join(last_violations),
        )

    # If a critique-triggered retry itself failed to converge structurally/within window,
    # fall back to the earlier converged candidate and escalate non-blockingly.
    if last_converged_plan is not None and last_converged_check is not None:
        esc = TaskPlanEscalation(
            deliverable_id=deliverable.id,
            deliverable_name=d_name,
            milestone_id=milestone.id,
            reason="critique_exhausted",
            attempts=attempt,
            available_working_days=available_days,
            window_start=deliv_start,
            window_finish=deliv_finish,
            last_p50_days=last_converged_check.critical_path_p50_days,
            last_p80_days=last_converged_check.critical_path_p80_days,
            last_violations=last_critique_findings or last_violations,
            recommended_actions=[
                f"Review tasks for {deliverable.id} in Fact Review for specificity and acceptance-criteria coverage",
            ],
        )
        esc_note = esc.format_note()
        logger.warning(
            "SCH-10 critique retry for %s failed structural/window check; keeping converged attempt %d. %s",
            deliverable.id,
            last_converged_attempt,
            esc_note,
        )
        provider_info = getattr(llm_client, "last_provider_info", None) or {}
        return DeliverableTaskPlanResult(
            deliverable_id=deliverable.id,
            plan=last_converged_plan,
            check=last_converged_check,
            attempts=attempt,
            provider_used=provider_info.get("provider") or getattr(llm_client, "primary_provider", None),
            provider_matches_default=provider_info.get("matches_default"),
            provider_selection=provider_info.get("selection"),
            critique_result=last_critique_result,
            critique_attempts=critique_attempts,
            critique_escalations=[esc],
            critique_notes=[esc_note],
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
