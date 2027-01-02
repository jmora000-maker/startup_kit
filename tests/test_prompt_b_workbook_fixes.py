"""Unit and integration tests for Prompt B (Workbook Bugs 3, 4, and 5).

- Bug 3: Questions Log excludes commercial content via shared COMMERCIAL_EXCLUSION_REGEX.
- Bug 4: Questions Log routes owners by subject matter instead of hardcoding 'Talent PM'.
- Bug 5: SCH-07 task planning constrains PlannedTask.owner_role to the actual staffed roster.
"""

from datetime import date
from pathlib import Path
from typing import List

import openpyxl

from src.core.models import (
    AWARD_DATE_SOURCE_STATED,
    Deliverable,
    Milestone,
    ProjectStartupCharter,
    StartupKitBaseline,
)
from src.generators.formatting import COMMERCIAL_EXCLUSION_REGEX
from src.generators.pmo_workbook import export_pmo_workbook
from src.generators.pmo_workbook.builder import build_workbook_model, route_question_owner
from src.generators.pmo_workbook.task_planning import (
    DEFAULT_STAFFED_ROSTER_ROLES,
    TASK_PLANNING_SYSTEM_PROMPT,
    UNASSIGNED_OWNER_PLACEHOLDER,
    DeliverableTaskPlan,
    PlannedTask,
    build_staffed_roster,
    find_owner_role_violations,
    plan_deliverable_tasks,
)
from src.llm.client import MockLLMClient


def _innfact_workbook_baseline() -> StartupKitBaseline:
    """InnFACT Advisors T&M (Jan 4-15, 2027) baseline with Q-09, Q-10, and talent questions."""
    return StartupKitBaseline(
        project_name="InnFACT Product Discovery Phase",
        contract_type="Time and Materials",
        governance_tier="Partnered",
        sow_awarded_date=date(2027, 1, 4),
        sow_end_date=date(2027, 1, 15),
        award_date_source=AWARD_DATE_SOURCE_STATED,
        charter=ProjectStartupCharter(
            project_name="InnFACT Product Discovery Phase",
            client_name="InnFACT Advisors LLC",
            contract_type="Time and Materials",
            delivery_manager="Jordan Delivery",
            talent_pm="Taylor Talent",
            pmo_lead="James Mora",
        ),
        milestones=[
            Milestone(
                id="M1",
                description="Final Readout and Discovery Sign-Off",
                external_date=date(2027, 1, 15),
            ),
        ],
        deliverables=[
            Deliverable(
                id="DEL-01",
                name="Portfolio Intelligence Product Discovery Report",
                description="Discovery findings, prioritized dashboard recommendations, and MVP roadmap.",
                owner="Delivery Manager",
                acceptance_criteria="Delivered and walked through during Final Readout.",
                evidence_required="Signed discovery report and readout deck.",
                review_window="10 business days",
            ),
        ],
        open_questions=[
            "Is the January 4, 2027 start date firm, and will the Prepayment be processed before that date?",
            "Who will sign the Sign-Off document, and is there a backup approver if Mary Jo Finocchiaro is unavailable?",
            "What is the invoice schedule and fee cap for Phase 2 work?",
            "Will the client provide access to the existing dashboard repository and PRD before the workshop?",
            "Do we need a talent backfill plan if a team member is out during the engagement?",
        ],
        backlog_seed=[],
        communications_plan=[],
        raid_items=[],
    )


def _valid_plan_client() -> MockLLMClient:
    client = MockLLMClient()
    client.set_response(
        DeliverableTaskPlan,
        DeliverableTaskPlan(
            deliverable_id="DEL-01",
            tasks=[
                PlannedTask(
                    task_id="T1",
                    name="Review PRD and existing Portfolio Intelligence dashboards",
                    owner_role="Talent PM",
                    depends_on=[],
                    duration_p50_days=1.0,
                    duration_p80_days=1.5,
                    rationale="Grounds discovery recommendations in current artifacts.",
                ),
                PlannedTask(
                    task_id="T2",
                    name="Draft Portfolio Intelligence Product Discovery Report and MVP roadmap",
                    owner_role=UNASSIGNED_OWNER_PLACEHOLDER,
                    depends_on=["T1"],
                    duration_p50_days=2.0,
                    duration_p80_days=2.5,
                    rationale="Synthesizes dashboard priorities and roadmap deliverables.",
                ),
                PlannedTask(
                    task_id="T3",
                    name="Compile evidence pack and submit Final Readout package",
                    owner_role="Talent PM",
                    depends_on=["T2"],
                    duration_p50_days=1.0,
                    duration_p80_days=1.0,
                    rationale="Stops at submission prior to downstream client review.",
                ),
            ],
        ),
    )
    return client


def test_bug3_questions_log_filters_commercial_content():
    baseline = _innfact_workbook_baseline()
    wb = build_workbook_model(baseline, start_date=date(2027, 1, 4), llm_client=_valid_plan_client())

    q_texts = [r.description for r in wb.question_rows]
    assert not any("prepayment" in t.lower() for t in q_texts)
    assert not any("invoice" in t.lower() or "fee cap" in t.lower() for t in q_texts)
    for t in q_texts:
        assert not COMMERCIAL_EXCLUSION_REGEX.search(t)

    # Non-commercial questions survive.
    assert any("Sign-Off" in t for t in q_texts)
    assert any("dashboard repository" in t for t in q_texts)
    assert any("talent backfill" in t for t in q_texts)


def test_bug4_questions_log_routes_owner_by_subject_matter():
    q09 = "Who will sign the Sign-Off document, and is there a backup approver if Mary Jo Finocchiaro is unavailable?"
    q_delivery = "Will the client provide access to the existing dashboard repository and PRD before the workshop?"
    q_talent = "Do we need a talent backfill plan if a team member is out during the engagement?"

    assert route_question_owner(q09) == "PMO Lead"
    assert route_question_owner(q_delivery) == "Delivery Manager"
    assert route_question_owner(q_talent) == "Talent PM"

    baseline = _innfact_workbook_baseline()
    wb = build_workbook_model(baseline, start_date=date(2027, 1, 4), llm_client=_valid_plan_client())
    by_desc = {r.description: r.owner for r in wb.question_rows}

    assert by_desc[q09] != "Talent PM"
    assert by_desc[q09] == "PMO Lead"
    assert by_desc[q_delivery] == "Delivery Manager"
    assert by_desc[q_talent] == "Talent PM"


def test_bug5_task_planning_prompt_and_field_description_constrain_to_staffed_roster():
    desc = PlannedTask.model_fields["owner_role"].description or ""
    for invented in ("Solution Architect", "Data Engineer", "Client Stakeholder"):
        assert invented not in desc
    assert "Talent PM" in desc
    assert UNASSIGNED_OWNER_PLACEHOLDER in desc
    assert "oversight-only" in desc.lower()
    assert "staffed roster" in TASK_PLANNING_SYSTEM_PROMPT.lower()
    assert UNASSIGNED_OWNER_PLACEHOLDER in TASK_PLANNING_SYSTEM_PROMPT

    # General charter constant preserved untouched
    assert DEFAULT_STAFFED_ROSTER_ROLES == ("PMO Lead", "Delivery Manager", "Talent PM")

    # Execution task roster excludes oversight-only roles (PMO Lead, Delivery Manager)
    baseline = _innfact_workbook_baseline()
    roles, block = build_staffed_roster(baseline.charter)
    assert roles == ["Talent PM"]
    assert "PMO Lead" not in roles
    assert "Delivery Manager" not in roles
    assert "Taylor Talent" in block
    assert "James Mora" not in block
    assert "Jordan Delivery" not in block


def test_bug5_fabricated_owner_role_rejected_and_retried_to_staffed_roster():
    baseline = _innfact_workbook_baseline()
    roles, roster_block = build_staffed_roster(baseline.charter)
    bad_plan = DeliverableTaskPlan(
        deliverable_id="DEL-01",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Analyze dashboard requirements",
                owner_role="Solution Architect",
                depends_on=[],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
            ),
            PlannedTask(
                task_id="T2",
                name="Build discovery findings deck",
                owner_role="UX Lead",
                depends_on=["T1"],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
            ),
        ],
    )
    errs = find_owner_role_violations(bad_plan, roles)
    assert len(errs) == 2
    assert "OWNER ROLE VIOLATION" in errs[0]
    assert "Solution Architect" in errs[0]
    assert "UX Lead" in errs[1]

    # Oversight-only roles (PMO Lead, Delivery Manager) must also be rejected
    oversight_plan = DeliverableTaskPlan(
        deliverable_id="DEL-01",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Analyze dashboard requirements",
                owner_role="Delivery Manager",
                depends_on=[],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
            ),
            PlannedTask(
                task_id="T2",
                name="Compile discovery findings deck and submit",
                owner_role="PMO Lead",
                depends_on=["T1"],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
            ),
        ],
    )
    oversight_errs = find_owner_role_violations(oversight_plan, roles)
    assert len(oversight_errs) == 2
    assert "oversight-only" in oversight_errs[0].lower()
    assert "Delivery Manager" in oversight_errs[0]
    assert "PMO Lead" in oversight_errs[1]
    assert UNASSIGNED_OWNER_PLACEHOLDER in oversight_errs[0]

    good_plan = DeliverableTaskPlan(
        deliverable_id="DEL-01",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Analyze dashboard requirements",
                owner_role="Talent PM",
                depends_on=[],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
            ),
            PlannedTask(
                task_id="T2",
                name="Compile discovery findings deck and submit",
                owner_role=UNASSIGNED_OWNER_PLACEHOLDER,
                depends_on=["T1"],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
            ),
        ],
    )
    assert find_owner_role_violations(good_plan, roles) == []

    prompts: List[str] = []
    client = MockLLMClient()

    def respond(prompt: str) -> DeliverableTaskPlan:
        prompts.append(prompt)
        return oversight_plan if len(prompts) == 1 else good_plan

    client.set_response(DeliverableTaskPlan, respond)
    res = plan_deliverable_tasks(
        deliverable=baseline.deliverables[0],
        milestone=baseline.milestones[0],
        deliv_start=date(2027, 1, 4),
        deliv_finish=date(2027, 1, 15),
        llm_client=client,
        max_retries=2,
        allowed_owner_roles=roles,
        staffed_roster_block=roster_block,
    )
    assert res.attempts == 2
    assert "STAFFED ROSTER" in prompts[0]
    assert "Taylor Talent" in prompts[0]
    assert UNASSIGNED_OWNER_PLACEHOLDER in prompts[0]
    assert "OWNER ROLE VIOLATION" in prompts[1]
    assert "oversight-only" in prompts[1].lower()
    actual_owners = {st.task.owner_role for st in res.check.scheduled_tasks}
    assert actual_owners == {"Talent PM", UNASSIGNED_OWNER_PLACEHOLDER}
    assert "PMO Lead" not in actual_owners
    assert "Delivery Manager" not in actual_owners


def test_bug8_unassigned_placeholder_accepted_without_retry():
    baseline = _innfact_workbook_baseline()
    roles, roster_block = build_staffed_roster(baseline.charter)
    unassigned_plan = DeliverableTaskPlan(
        deliverable_id="DEL-01",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Conduct technical architecture discovery workshop",
                owner_role=UNASSIGNED_OWNER_PLACEHOLDER,
                depends_on=[],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
                rationale="Requires specialist owner not staffed on the execution roster.",
            ),
            PlannedTask(
                task_id="T2",
                name="Compile Portfolio Intelligence Product Discovery Report",
                owner_role="Talent PM",
                depends_on=["T1"],
                duration_p50_days=1.0,
                duration_p80_days=1.5,
                rationale="Talent PM coordinates final packaging.",
            ),
        ],
    )
    client = MockLLMClient()
    client.set_response(DeliverableTaskPlan, unassigned_plan)
    res = plan_deliverable_tasks(
        deliverable=baseline.deliverables[0],
        milestone=baseline.milestones[0],
        deliv_start=date(2027, 1, 4),
        deliv_finish=date(2027, 1, 15),
        llm_client=client,
        max_retries=2,
        allowed_owner_roles=roles,
        staffed_roster_block=roster_block,
    )
    assert res.attempts == 1
    assert {st.task.owner_role for st in res.check.scheduled_tasks} == {
        UNASSIGNED_OWNER_PLACEHOLDER,
        "Talent PM",
    }


def test_exported_innfact_workbook_openpyxl_checks(tmp_path: Path):
    baseline = _innfact_workbook_baseline()
    res = export_pmo_workbook(
        baseline,
        tmp_path,
        start_date=date(2027, 1, 4),
        llm_client=_valid_plan_client(),
    )
    wb = openpyxl.load_workbook(res.file_path, data_only=True)

    # Questions Log checks (Bugs 3 & 4)
    q_ws = wb["Questions Log"]
    q_header_row = next(
        r for r in range(1, 10)
        if any(str(q_ws.cell(r, c).value or "").strip() == "Question ID" for c in range(1, q_ws.max_column + 1))
    )
    q_cols = {str(q_ws.cell(q_header_row, c).value or "").strip(): c for c in range(1, q_ws.max_column + 1)}
    q_rows = []
    for r in range(q_header_row + 1, q_ws.max_row + 1):
        qid = q_ws.cell(r, q_cols["Question ID"]).value
        if qid:
            q_rows.append((str(qid), str(q_ws.cell(r, q_cols["Question"]).value or ""), str(q_ws.cell(r, q_cols["Owner"]).value or "")))

    assert len(q_rows) == 3
    assert not any("prepayment" in desc.lower() for _, desc, _ in q_rows)
    assert not any("invoice" in desc.lower() or "fee cap" in desc.lower() for _, desc, _ in q_rows)
    sign_off_row = next(row for row in q_rows if "Sign-Off" in row[1])
    assert sign_off_row[2] == "PMO Lead"

    # WBS Task owner checks: 100% of Task rows must be unassigned with warning fill
    w_ws = wb["WBS"]
    w_header_row = next(
        r for r in range(1, 10)
        if any(str(w_ws.cell(r, c).value or "").strip() == "WBS Code" for c in range(1, w_ws.max_column + 1))
    )
    w_cols = {str(w_ws.cell(w_header_row, c).value or "").strip(): c for c in range(1, w_ws.max_column + 1)}
    task_owners = set()
    unassigned_fills = []
    for r in range(w_header_row + 1, w_ws.max_row + 1):
        etype = str(w_ws.cell(r, w_cols["Element Type"]).value or "").strip()
        if etype == "Task":
            owner_cell = w_ws.cell(r, w_cols["Owner"])
            owner = str(owner_cell.value or "").strip()
            task_owners.add(owner)
            unassigned_fills.append(owner_cell.fill.fgColor.rgb)
    assert task_owners == {UNASSIGNED_OWNER_PLACEHOLDER}
    assert "PMO Lead" not in task_owners
    assert "Delivery Manager" not in task_owners
    assert "Talent PM" not in task_owners
    # Warning fill applied consistently with RAID Log / Questions Log
    from src.generators.pmo_workbook.writer import FILL_WARNING
    assert unassigned_fills and all(rgb == FILL_WARNING.fgColor.rgb for rgb in unassigned_fills)
