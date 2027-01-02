"""Unit and integration tests for SCH-10 post-convergence task-plan genericness critique."""

from datetime import date
from pathlib import Path
from typing import List

from src.config import config
from src.core.models import (
    Deliverable,
    Milestone,
    OutputSelection,
    ProjectStartupCharter,
    StartupKitBaseline,
)
from src.generators.pmo_workbook.task_planning import (
    TASK_PLAN_CRITIQUE_SYSTEM_PROMPT,
    DeliverableTaskPlan,
    PlannedTask,
    TaskPlanCritiqueResult,
    find_generic_boilerplate_violations,
    plan_deliverable_tasks,
)
from src.llm.client import MockLLMClient
from src.orchestrator import StartupKitController


def _del_02_fixture() -> tuple[Deliverable, Milestone]:
    deliverable = Deliverable(
        id="DEL-02",
        name="Azure AD / MSAL Authentication Integration",
        description=(
            "Implement interactive Azure AD login/logout, silent token refresh, and "
            "session propagation from the micro-frontend shell to all ARC remotes."
        ),
        owner="Frontend Engineer",
        acceptance_criteria=[
            "Auth flow succeeds 100% of runs",
            "Session propagated to remotes",
            "Silent token refresh works",
        ],
        evidence_required="Automated test execution records and working-software verification in target environment.",
        review_window="10 business days from notice of milestone completion",
    )
    milestone = Milestone(
        id="M1",
        description="Foundation accepted: micro-frontend shell and Azure AD/MSAL auth operational.",
    )
    return deliverable, milestone


def _del_35_fixture() -> tuple[Deliverable, Milestone]:
    deliverable = Deliverable(
        id="DEL-35",
        name="Training Materials and User Documentation",
        description=(
            "Produce end-user guides, administrator runbook, and training slide deck "
            "covering final ARC workflows."
        ),
        owner="Talent PM",
        acceptance_criteria="Training materials and user documentation delivered and internally QA-reviewed.",
        evidence_required="Versioned documentation package and training deck.",
        review_window="10 business days from notice of milestone completion",
    )
    milestone = Milestone(
        id="M4",
        description="Production readiness and handover documentation complete.",
    )
    return deliverable, milestone


def _specific_del_02_plan() -> DeliverableTaskPlan:
    return DeliverableTaskPlan(
        deliverable_id="DEL-02",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Confirm Azure AD app registration, tenant scopes, and redirect URIs",
                owner_role="Solution Architect",
                depends_on=[],
                duration_p50_days=2.0,
                duration_p80_days=3.0,
                rationale="Tenant admin approvals are the primary lead-time risk for shell and remote callbacks.",
            ),
            PlannedTask(
                task_id="T2",
                name="Implement MSAL login/logout, silent token refresh, and remote session propagation",
                owner_role="Frontend Engineer",
                depends_on=["T1"],
                duration_p50_days=6.0,
                duration_p80_days=8.0,
                rationale="Covers all three auth acceptance criteria inside the micro-frontend shell.",
            ),
            PlannedTask(
                task_id="T3",
                name="Run automated auth test suite across repeated executions in target environment",
                owner_role="QA Automation Engineer",
                depends_on=["T2"],
                duration_p50_days=3.0,
                duration_p80_days=4.0,
                rationale="Generates execution records verifying 100% success across runs.",
            ),
            PlannedTask(
                task_id="T4",
                name="Compile auth evidence pack and submit milestone completion notice",
                owner_role="Talent PM",
                depends_on=["T3"],
                duration_p50_days=1.0,
                duration_p80_days=2.0,
                rationale="Stops at submission; 10-business-day client review runs downstream.",
            ),
        ],
    )


def _generic_del_02_plan() -> DeliverableTaskPlan:
    return DeliverableTaskPlan(
        deliverable_id="DEL-02",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Do work",
                owner_role="Delivery Team",
                depends_on=[],
                duration_p50_days=3.0,
                duration_p80_days=4.0,
                rationale="Standard work step.",
            ),
            PlannedTask(
                task_id="T2",
                name="Review work",
                owner_role="Talent PM",
                depends_on=["T1"],
                duration_p50_days=2.0,
                duration_p80_days=3.0,
                rationale="Review the work.",
            ),
            PlannedTask(
                task_id="T3",
                name="Finalize deliverable",
                owner_role="Talent PM",
                depends_on=["T2"],
                duration_p50_days=1.0,
                duration_p80_days=2.0,
                rationale="Finalize everything.",
            ),
        ],
    )


def test_config_has_max_task_plan_critique_retries_default_one():
    assert config.max_task_plan_critique_retries == 1


def test_critique_prompt_and_schema_cover_four_points():
    prompt_lower = TASK_PLAN_CRITIQUE_SYSTEM_PROMPT.lower()
    assert "entity/keyword anchoring" in prompt_lower
    assert "work-type-mismatch" in prompt_lower or "boilerplate detection" in prompt_lower
    assert "acceptance-criteria" in prompt_lower
    assert "rationale non-genericness" in prompt_lower

    failed = TaskPlanCritiqueResult(
        passed=False,
        summary="Tasks are generic and omit MSAL acceptance criteria.",
        entity_anchoring_ok=False,
        work_type_fit_ok=True,
        acceptance_evidence_ok=False,
        rationale_quality_ok=False,
        findings=[
            "T1 ('Do work') does not mention Azure AD app registration or tenant configuration.",
            "No task verifies silent token refresh or produces automated test execution records.",
        ],
    )
    feedback = failed.format_feedback()
    assert "Tasks are generic" in feedback
    assert "Azure AD app registration" in feedback
    assert "automated test execution records" in feedback


def test_deterministic_precheck_flags_generic_and_sdlc_mismatch_but_passes_specific():
    del_02, _ = _del_02_fixture()
    assert find_generic_boilerplate_violations(_specific_del_02_plan(), del_02) == []

    generic_findings = find_generic_boilerplate_violations(_generic_del_02_plan(), del_02)
    assert len(generic_findings) == 3
    assert all("GENERIC TASK NAME" in f for f in generic_findings)

    del_35, _ = _del_35_fixture()
    mismatched_doc_plan = DeliverableTaskPlan(
        deliverable_id="DEL-35",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Draft end-user guides and admin runbook",
                owner_role="Technical Writer",
                depends_on=[],
                duration_p50_days=4.0,
                duration_p80_days=6.0,
            ),
            PlannedTask(
                task_id="T2",
                name="Write unit tests and open pull request for documentation",
                owner_role="Developer",
                depends_on=["T1"],
                duration_p50_days=2.0,
                duration_p80_days=3.0,
            ),
        ],
    )
    mismatch_findings = find_generic_boilerplate_violations(mismatched_doc_plan, del_35)
    assert len(mismatch_findings) == 1
    assert "WORK-TYPE MISMATCH" in mismatch_findings[0]
    assert "T2" in mismatch_findings[0]


def test_failing_critique_triggers_single_retry_with_feedback_in_next_prompt():
    del_02, milestone = _del_02_fixture()
    planning_prompts: List[str] = []
    critique_prompts: List[str] = []

    plans = [_generic_del_02_plan(), _specific_del_02_plan()]
    critiques = [
        TaskPlanCritiqueResult(
            passed=False,
            summary="Plan uses placeholder task names and omits Azure AD/MSAL verification.",
            entity_anchoring_ok=False,
            work_type_fit_ok=True,
            acceptance_evidence_ok=False,
            rationale_quality_ok=False,
            findings=[
                "T1-T3 are generic placeholders; anchor tasks to Azure AD app registration, MSAL login, and silent refresh.",
                "Add a QA task producing automated test execution records for the 100% auth success criterion.",
            ],
        ),
        TaskPlanCritiqueResult(
            passed=True,
            summary="Plan is specifically tailored to Azure AD/MSAL and covers all acceptance criteria.",
            entity_anchoring_ok=True,
            work_type_fit_ok=True,
            acceptance_evidence_ok=True,
            rationale_quality_ok=True,
            findings=[],
        ),
    ]

    client = MockLLMClient()

    def respond_plan(prompt: str) -> DeliverableTaskPlan:
        planning_prompts.append(prompt)
        return plans[len(planning_prompts) - 1]

    def respond_critique(prompt: str) -> TaskPlanCritiqueResult:
        critique_prompts.append(prompt)
        return critiques[len(critique_prompts) - 1]

    client.set_response(DeliverableTaskPlan, respond_plan)
    client.set_response(TaskPlanCritiqueResult, respond_critique)

    result = plan_deliverable_tasks(
        deliverable=del_02,
        milestone=milestone,
        deliv_start=date(2026, 10, 5),
        deliv_finish=date(2026, 11, 10),
        llm_client=client,
        acceptance_mode="per-milestone",
        max_retries=2,
        max_critique_retries=1,
        context_items=["HS-4763: Azure AD / MSAL authentication integration, propagated to remotes"],
    )

    assert len(planning_prompts) == 2
    assert len(critique_prompts) == 2
    assert result.attempts == 2
    assert result.critique_attempts == 2
    assert result.critique_result is not None and result.critique_result.passed is True
    assert result.critique_escalations == []
    assert result.critique_notes == []

    # Verify actionable critique feedback reached the retry planning prompt
    retry_prompt = planning_prompts[1]
    assert "SPECIFICITY/QUALITY CRITIQUE FAILED" in retry_prompt
    assert "Azure AD app registration, MSAL login, and silent refresh" in retry_prompt
    assert "automated test execution records" in retry_prompt
    assert result.plan.tasks[0].name.startswith("Confirm Azure AD")


def test_critique_does_not_run_on_non_converged_attempts():
    del_02, milestone = _del_02_fixture()
    planning_calls = 0
    critique_calls = 0

    too_long_plan = DeliverableTaskPlan(
        deliverable_id="DEL-02",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Implement Azure AD / MSAL auth integration",
                owner_role="Frontend Engineer",
                depends_on=[],
                duration_p50_days=10.0,
                duration_p80_days=12.0,
                rationale="Long single task exceeding 5wd window.",
            ),
        ],
    )

    def respond_plan(prompt: str) -> DeliverableTaskPlan:
        nonlocal planning_calls
        planning_calls += 1
        return too_long_plan if planning_calls == 1 else DeliverableTaskPlan(
            deliverable_id="DEL-02",
            tasks=[
                PlannedTask(
                    task_id="T1",
                    name="Configure Azure AD / MSAL and verify silent token refresh",
                    owner_role="Frontend Engineer",
                    depends_on=[],
                    duration_p50_days=4.0,
                    duration_p80_days=5.0,
                    rationale="Parallelized setup fits within 5wd window.",
                ),
            ],
        )

    def respond_critique(prompt: str) -> TaskPlanCritiqueResult:
        nonlocal critique_calls
        critique_calls += 1
        return TaskPlanCritiqueResult(
            passed=True,
            summary="Tailored to DEL-02.",
            entity_anchoring_ok=True,
            work_type_fit_ok=True,
            acceptance_evidence_ok=True,
            rationale_quality_ok=True,
            findings=[],
        )

    client = MockLLMClient()
    client.set_response(DeliverableTaskPlan, respond_plan)
    client.set_response(TaskPlanCritiqueResult, respond_critique)

    result = plan_deliverable_tasks(
        deliverable=del_02,
        milestone=milestone,
        deliv_start=date(2026, 10, 5),
        deliv_finish=date(2026, 10, 9),  # 5 working days
        llm_client=client,
        max_retries=2,
        max_critique_retries=1,
    )

    assert planning_calls == 2
    assert critique_calls == 1
    assert result.attempts == 2
    assert result.critique_attempts == 1


def test_critique_budget_exhaustion_escalates_non_blockingly():
    del_35, milestone = _del_35_fixture()
    planning_calls = 0
    critique_calls = 0

    generic_doc_plan = DeliverableTaskPlan(
        deliverable_id="DEL-35",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Draft document",
                owner_role="Consultant",
                depends_on=[],
                duration_p50_days=3.0,
                duration_p80_days=4.0,
                rationale="Draft the deliverable.",
            ),
            PlannedTask(
                task_id="T2",
                name="Run unit tests",
                owner_role="Developer",
                depends_on=["T1"],
                duration_p50_days=2.0,
                duration_p80_days=3.0,
                rationale="Test it.",
            ),
        ],
    )

    def respond_plan(prompt: str) -> DeliverableTaskPlan:
        nonlocal planning_calls
        planning_calls += 1
        return generic_doc_plan

    def respond_critique(prompt: str) -> TaskPlanCritiqueResult:
        nonlocal critique_calls
        critique_calls += 1
        return TaskPlanCritiqueResult(
            passed=False,
            summary="Plan still contains SDLC boilerplate for a documentation deliverable.",
            entity_anchoring_ok=False,
            work_type_fit_ok=False,
            acceptance_evidence_ok=False,
            rationale_quality_ok=False,
            findings=["T2 ('Run unit tests') does not belong on Training Materials and User Documentation."],
        )

    client = MockLLMClient()
    client.set_response(DeliverableTaskPlan, respond_plan)
    client.set_response(TaskPlanCritiqueResult, respond_critique)

    # Must NOT raise TaskPlanningError — escalates via notes and returns the last converged plan.
    result = plan_deliverable_tasks(
        deliverable=del_35,
        milestone=milestone,
        deliv_start=date(2027, 3, 3),
        deliv_finish=date(2027, 3, 30),
        llm_client=client,
        max_retries=2,
        max_critique_retries=1,
    )

    assert planning_calls == 2  # 1 initial + 1 critique retry
    assert critique_calls == 2  # checked first converged + post-retry converged
    assert result.attempts == 2
    assert result.critique_result is not None and result.critique_result.passed is False
    assert len(result.critique_escalations) == 1
    assert result.critique_escalations[0].reason == "critique_exhausted"
    assert result.critique_escalations[0].deliverable_id == "DEL-35"
    assert len(result.critique_notes) == 1
    assert "critique_exhausted" in result.critique_notes[0]
    assert "DEL-35" in result.critique_notes[0]
    assert "WORK-TYPE MISMATCH" in result.critique_notes[0]


def test_critique_exhausted_reaches_schedule_artifact_notes(tmp_path: Path):
    baseline = StartupKitBaseline(
        project_name="SCH10 Escalation Test",
        governance_tier="Partnered",
        contract_type="Time and Materials",
        charter=ProjectStartupCharter(
            project_name="SCH10 Escalation Test",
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
                name="Risks, Dependencies and Mitigation Register",
                description="Produce and validate Risks, Dependencies and Mitigation Register with stakeholders.",
                owner="Talent PM",
                acceptance_criteria="Signed off by Acme engagement lead.",
                evidence_required="Approved register document.",
            )
        ],
        backlog_seed=[],
        communications_plan=[],
        raid_items=[],
    )

    generic_plan = DeliverableTaskPlan(
        deliverable_id="DEL-01",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Do work",
                owner_role="Talent PM",
                depends_on=[],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
                rationale="Generic step.",
            ),
            PlannedTask(
                task_id="T2",
                name="Run unit tests",
                owner_role="Delivery Manager",
                depends_on=["T1"],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
                rationale="Test it.",
            ),
        ],
    )
    failing_critique = TaskPlanCritiqueResult(
        passed=False,
        summary="Plan is generic and contains SDLC boilerplate for a register deliverable.",
        entity_anchoring_ok=False,
        work_type_fit_ok=False,
        acceptance_evidence_ok=False,
        rationale_quality_ok=False,
        findings=["T1 ('Do work') is generic boilerplate; T2 ('Run unit tests') does not fit a risk register."],
    )

    client = MockLLMClient()
    client.set_response(DeliverableTaskPlan, generic_plan)
    client.set_response(TaskPlanCritiqueResult, failing_critique)

    controller = StartupKitController(llm_client=client)
    result = controller.generate_from_baseline(
        baseline,
        tmp_path,
        outputs=OutputSelection(
            kit=False,
            checklist=False,
            workbook=True,
            slides=False,
            client_deck=False,
            scope_baseline=False,
        ),
        start_date=date(2026, 10, 5),
    )

    sched = result.artifacts["schedule"]
    assert sched.status == "complete"
    assert sched.files
    assert any("DEL-01" in n and "critique_exhausted" in n for n in sched.notes)
    assert any("GENERIC TASK NAME" in n or "WORK-TYPE MISMATCH" in n for n in sched.notes)
