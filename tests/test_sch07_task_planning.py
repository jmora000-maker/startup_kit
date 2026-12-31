"""Unit and integration tests for SCH-07 LLM-based task planning and CPM convergence loop."""

from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from src.core.models import (
    Deliverable,
    Milestone,
    OutputSelection,
    ProjectStartupCharter,
    StartupKitBaseline,
)
from src.generators.pmo_workbook.builder import build_workbook_model
from src.generators.pmo_workbook.task_planning import (
    DeliverableTaskPlan,
    PlannedTask,
    TaskPlanningError,
    check_plan_against_window,
    compute_deliverable_risk_flag,
    plan_deliverable_tasks,
    rollup_milestone_risk,
    validate_task_plan_structure,
)
from src.llm.client import MockLLMClient
from src.orchestrator import StartupKitController


def _make_baseline(*, deliv_name: str = "Risks, Dependencies and Mitigation Register") -> StartupKitBaseline:
    return StartupKitBaseline(
        project_name="SCH07 Test Project",
        governance_tier="Partnered",
        contract_type="Time and Materials",
        charter=ProjectStartupCharter(
            project_name="SCH07 Test Project",
            client_name="Acme Corp",
            contract_type="Time and Materials",
            delivery_manager="Jane Doe",
            talent_pm="John Smith",
            pmo_lead="Sarah Connor",
        ),
        milestones=[
            Milestone(id="M1", description="Phase 1 Discovery Complete (weeks 1-2)"),
        ],
        deliverables=[
            Deliverable(
                id="DEL-01",
                name=deliv_name,
                description=f"Produce and validate {deliv_name} with stakeholders.",
                owner="Talent PM",
                acceptance_criteria="Signed off by Acme engagement lead.",
                evidence_required="Approved register document.",
            )
        ],
        backlog_seed=[],
        communications_plan=[],
        raid_items=[],
    )


def test_schema_rejects_p80_less_than_p50_and_has_no_date_fields():
    assert "planned_start" not in PlannedTask.model_fields
    assert "planned_finish" not in PlannedTask.model_fields
    assert "planned_start" not in DeliverableTaskPlan.model_fields

    with pytest.raises(ValidationError):
        PlannedTask(
            task_id="T1",
            name="Draft charter",
            owner_role="Talent PM",
            depends_on=[],
            duration_p50_days=2.0,
            duration_p80_days=1.0,
        )


def test_cycle_detection_rejects_cyclic_graph_before_cpm():
    cyclic_plan = DeliverableTaskPlan(
        deliverable_id="DEL-01",
        tasks=[
            PlannedTask(task_id="T1", name="Step A", owner_role="Talent PM", depends_on=["T3"], duration_p50_days=1.0, duration_p80_days=1.5),
            PlannedTask(task_id="T2", name="Step B", owner_role="Talent PM", depends_on=["T1"], duration_p50_days=1.0, duration_p80_days=1.5),
            PlannedTask(task_id="T3", name="Step C", owner_role="Talent PM", depends_on=["T2"], duration_p50_days=1.0, duration_p80_days=1.5),
        ],
    )
    errors = validate_task_plan_structure(cyclic_plan, "DEL-01")
    assert any("cycle" in e.lower() for e in errors)

    check = check_plan_against_window(
        cyclic_plan,
        deliv_start=date(2026, 10, 5),
        deliv_finish=date(2026, 10, 9),
        expected_deliverable_id="DEL-01",
    )
    assert not check.fits_p50
    assert check.structural_errors
    assert any("cycle" in e.lower() for e in check.structural_errors)
    assert check.scheduled_tasks == []
    assert check.violation_message and "STRUCTURAL/GRAPH VIOLATION" in check.violation_message


def test_self_link_unknown_dep_and_deliverable_mismatch_rejected():
    bad_plan = DeliverableTaskPlan(
        deliverable_id="DEL-99",
        tasks=[
            PlannedTask(task_id="T1", name="Self loop", owner_role="Talent PM", depends_on=["T1", "T99"], duration_p50_days=1.0, duration_p80_days=1.0),
        ],
    )
    errors = validate_task_plan_structure(bad_plan, "DEL-01")
    assert any("deliverable_id mismatch" in e for e in errors)
    assert any("self-referencing" in e for e in errors)
    assert any("unknown task_id" in e for e in errors)


def test_cpm_parallel_branches_and_risk_flags():
    # Window: Mon Oct 5 to Fri Oct 9 (5 working days)
    # Parallel branches: T1 (1d) -> T2 (2d) [3d] and T1 (1d) -> T3 (1d) [2d] -> T4 (1d) [total P50 = 4d]
    # P80: T1 (1.2d) -> T2 (2.5d) -> T4 (1.5d) = 5.2d (overshoot 0.2d <= max(1.0, 1.25) -> MEDIUM)
    plan = DeliverableTaskPlan(
        deliverable_id="DEL-01",
        tasks=[
            PlannedTask(task_id="T1", name="Kickoff scoping", owner_role="Talent PM", depends_on=[], duration_p50_days=1.0, duration_p80_days=1.2),
            PlannedTask(task_id="T2", name="Draft risk matrix", owner_role="Consultant", depends_on=["T1"], duration_p50_days=2.0, duration_p80_days=2.5),
            PlannedTask(task_id="T3", name="Inventory dependencies", owner_role="Architect", depends_on=["T1"], duration_p50_days=1.0, duration_p80_days=1.2),
            PlannedTask(task_id="T4", name="Stakeholder sign-off", owner_role="Delivery Manager", depends_on=["T2", "T3"], duration_p50_days=1.0, duration_p80_days=1.5),
        ],
    )
    check = check_plan_against_window(plan, date(2026, 10, 5), date(2026, 10, 9), "DEL-01")
    assert check.fits_p50 is True
    assert check.fits_p80 is False
    assert check.available_working_days == 5
    assert check.critical_path_p50_days == 4.0
    assert check.critical_path_p80_days == 5.2
    assert check.critical_path_task_ids == ["T1", "T2", "T4"]
    assert check.risk_flag == "MEDIUM"

    by_id = {st.task.task_id: st for st in check.scheduled_tasks}
    assert by_id["T1"].planned_start == date(2026, 10, 5)
    assert by_id["T1"].planned_finish == date(2026, 10, 5)
    assert by_id["T2"].planned_start == date(2026, 10, 6)
    assert by_id["T2"].planned_finish == date(2026, 10, 7)
    assert by_id["T3"].planned_start == date(2026, 10, 6)
    assert by_id["T3"].planned_finish == date(2026, 10, 6)
    assert by_id["T4"].planned_start == date(2026, 10, 8)
    assert by_id["T4"].planned_finish == date(2026, 10, 8)
    assert by_id["T3"].is_critical_p50 is False
    assert by_id["T2"].is_critical_p50 is True


def test_risk_thresholds_and_milestone_rollup():
    assert compute_deliverable_risk_flag(5, 4.0, 5.0) == "LOW"
    assert compute_deliverable_risk_flag(5, 4.0, 6.25) == "MEDIUM"
    assert compute_deliverable_risk_flag(5, 4.0, 6.5) == "HIGH"
    assert compute_deliverable_risk_flag(5, 5.5, 6.0) == "HIGH"

    assert rollup_milestone_risk([]) == "LOW"
    assert rollup_milestone_risk(["LOW", "LOW"]) == "LOW"
    assert rollup_milestone_risk(["LOW", "MEDIUM"]) == "MEDIUM"
    assert rollup_milestone_risk(["LOW", "MEDIUM", "HIGH"]) == "HIGH"


def test_convergence_loop_retries_with_violation_feedback_and_converges():
    prompts = []
    client = MockLLMClient()
    attempts = [
        DeliverableTaskPlan(
            deliverable_id="DEL-01",
            tasks=[
                PlannedTask(task_id="T1", name="Gather inputs", owner_role="Talent PM", depends_on=[], duration_p50_days=2.0, duration_p80_days=2.5),
                PlannedTask(task_id="T2", name="Draft document", owner_role="Consultant", depends_on=["T1"], duration_p50_days=3.0, duration_p80_days=4.0),
                PlannedTask(task_id="T3", name="Review", owner_role="Delivery Manager", depends_on=["T2"], duration_p50_days=1.0, duration_p80_days=1.5),
            ],
        ),
        DeliverableTaskPlan(
            deliverable_id="DEL-01",
            tasks=[
                PlannedTask(task_id="T1", name="Gather inputs", owner_role="Talent PM", depends_on=[], duration_p50_days=1.0, duration_p80_days=1.2),
                PlannedTask(task_id="T2", name="Draft document", owner_role="Consultant", depends_on=["T1"], duration_p50_days=1.5, duration_p80_days=1.8),
                PlannedTask(task_id="T3", name="Review", owner_role="Delivery Manager", depends_on=["T2"], duration_p50_days=0.5, duration_p80_days=0.8),
            ],
        ),
    ]

    def respond(prompt: str) -> DeliverableTaskPlan:
        prompts.append(prompt)
        return attempts[len(prompts) - 1]

    client.set_response(DeliverableTaskPlan, respond)
    baseline = _make_baseline()
    res = plan_deliverable_tasks(
        deliverable=baseline.deliverables[0],
        milestone=baseline.milestones[0],
        deliv_start=date(2026, 10, 5),
        deliv_finish=date(2026, 10, 7),  # 3 working days
        llm_client=client,
        max_retries=2,
    )
    assert res.attempts == 2
    assert len(prompts) == 2
    assert "WINDOW FIT VIOLATION" in prompts[1]
    assert "T1 (2d) -> T2 (3d) -> T3 (1d)" in prompts[1]
    assert "+3 days" in prompts[1]
    assert res.check.critical_path_p50_days == 3.0
    assert res.check.risk_flag == "MEDIUM"


def test_convergence_exhaustion_raises_actionable_error_without_fallback(tmp_path: Path):
    always_too_long = DeliverableTaskPlan(
        deliverable_id="DEL-01",
        tasks=[
            PlannedTask(task_id="T1", name="Workshop", owner_role="Consultant", depends_on=[], duration_p50_days=3.0, duration_p80_days=4.0),
            PlannedTask(task_id="T2", name="Synthesis", owner_role="Consultant", depends_on=["T1"], duration_p50_days=3.0, duration_p80_days=4.0),
        ],
    )
    client = MockLLMClient()
    client.set_response(DeliverableTaskPlan, always_too_long)

    baseline = _make_baseline()
    with pytest.raises(TaskPlanningError) as exc_info:
        build_workbook_model(baseline, start_date=date(2026, 10, 5), llm_client=client)

    assert len(exc_info.value.escalations) == 1
    note = exc_info.value.escalation_notes[0]
    assert "DEL-01" in note
    assert "window_infeasible" in note
    assert "after 3 attempt(s)" in note
    assert "Suggested actions:" in note

    # Orchestrator surfaces actionable diagnostics on schedule ArtifactState
    controller = StartupKitController(llm_client=client)
    result = controller.generate_from_baseline(
        baseline,
        tmp_path,
        outputs=OutputSelection(kit=False, checklist=False, workbook=True, slides=False, client_deck=False, scope_baseline=False),
        start_date=date(2026, 10, 5),
    )
    sched = result.artifacts["schedule"]
    assert sched.status == "failed"
    assert sched.risk_flag == "HIGH"
    assert any("DEL-01" in n and "window_infeasible" in n for n in sched.notes)
    assert sched.files == {}


def test_orchestrator_requires_task_planning_even_without_llm_client(tmp_path: Path):
    baseline = _make_baseline()
    controller = StartupKitController(llm_client=MockLLMClient())
    controller.llm_client = None
    result = controller.generate_from_baseline(
        baseline,
        tmp_path,
        outputs=OutputSelection(kit=False, checklist=False, workbook=True, slides=False, client_deck=False, scope_baseline=False),
        start_date=date(2026, 10, 5),
    )
    sched = result.artifacts["schedule"]
    assert sched.status == "failed"
    assert any("llm_unavailable" in n for n in sched.notes)
    assert sched.files == {}


@pytest.mark.parametrize(
    "deliv_start,deliv_finish,expected_window",
    [
        (date(2027, 1, 4), date(2026, 11, 10), "Window: 2027-01-04 to 2026-11-10."),
        (None, date(2026, 11, 10), "Window: None to 2026-11-10."),
        (date(2027, 1, 4), None, "Window: 2027-01-04 to None."),
        (None, None, "Window: None to None."),
    ],
)
def test_missing_dates_escalation_note_exposes_window_dates(
    deliv_start, deliv_finish, expected_window
):
    baseline = _make_baseline(deliv_name="Estimated Timeline, Team Size and Effort")
    with pytest.raises(TaskPlanningError) as exc_info:
        plan_deliverable_tasks(
            deliverable=baseline.deliverables[0],
            milestone=baseline.milestones[0],
            deliv_start=deliv_start,
            deliv_finish=deliv_finish,
            llm_client=None,
        )

    note = exc_info.value.escalation_notes[0]
    assert "missing_dates after 0 attempt(s)." in note
    assert expected_window in note
