"""Tests for Next Steps (Client Slide 15 + Governance Slide 19) owner resolution and due-date extraction."""

from datetime import date
from pathlib import Path

import pptx
import pytest

from src.core.models import (
    AWARD_DATE_SOURCE_STATED,
    Deliverable,
    DependencyAssumptionItem,
    Milestone,
    ProjectStartupCharter,
    SOWInterpretationSummary,
    Stakeholder,
    StartupKitBaseline,
)
from src.generators.client_deck import export_client_deck
from src.generators.client_deck.builder import _extract_stated_due, build_slide15_model
from src.generators.governance_deck import export_governance_deck
from src.generators.governance_deck.builder import build_slide19_model
from src.generators.pmo_workbook.builder import build_workbook_model


def _innfact_tm_baseline(
    *,
    stakeholders=None,
    contract_type: str = "Time and Materials",
    delivery_manager: str = "[UNASSIGNED - TO BE CONFIRMED]",
    talent_pm: str = "[UNASSIGNED - TO BE CONFIRMED]",
    pmo_lead: str = "James Mora",
) -> StartupKitBaseline:
    """Build a T&M InnFACT Advisors (Jan 4-15, 2027) baseline reflecting real SOW obligations."""
    return StartupKitBaseline(
        project_name="InnFACT Product Discovery Phase",
        contract_type=contract_type,
        governance_tier="Partnered",
        sow_awarded_date=date(2027, 1, 4),
        sow_end_date=date(2027, 1, 15),
        award_date_source=AWARD_DATE_SOURCE_STATED,
        charter=ProjectStartupCharter(
            project_name="InnFACT Product Discovery Phase",
            client_name="InnFACT Advisors LLC",
            contract_type=contract_type,
            delivery_manager=delivery_manager,
            talent_pm=talent_pm,
            pmo_lead=pmo_lead,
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
                owner="Toptal Delivery Team",
                acceptance_criteria="Delivered and walked through during Final Readout.",
                review_window="10 business days",
            ),
        ],
        stakeholders=stakeholders if stakeholders is not None else [
            Stakeholder(name="James Mora", role="PMO Lead", organization="Toptal"),
        ],
        sow_interpretation=SOWInterpretationSummary(
            customer_obligations=[
                "Provide PRD, current dashboard files, and source files by end of business day 2.",
                "Agree priority order for reviewing dashboards at the Kickoff Workshop.",
                "Confirm views, priorities, and MVP scope decisions in writing by end of business day 7.",
            ],
            ambiguity_notes=[],
        ),
        dependencies_assumptions=[
            DependencyAssumptionItem(
                id="DEP-01",
                type="Dependency",
                description="Client provides access to Third Party Items by the end of the second business day.",
                status="Open",
            ),
        ],
    )


def test_non_client_lead_and_internal_staff_never_become_client_owner():
    """Bug 1: bare 'lead' or 'po' substring on non-client/Toptal staff must NOT resolve as client_owner."""
    baseline = _innfact_tm_baseline(
        stakeholders=[
            Stakeholder(name="James Mora", role="PMO Lead", organization="Toptal"),
            Stakeholder(name="Alex Vendor", role="Technical Lead", organization="Partner Ops"),
            Stakeholder(name="Sam Analyst", role="Reporting Analyst", organization="Partner Ops"),
            Stakeholder(name="Pat Advisor", role="Client Engagement Lead", organization="Toptal"),
        ],
    )

    s15 = build_slide15_model(baseline)
    g19 = build_slide19_model(baseline)

    for model in (s15, g19):
        for step in model.next_steps:
            assert step.owner == "InnFACT Advisors LLC"
            assert "Lead" not in step.owner
            assert step.owner not in ("James Mora", "Alex Vendor", "Sam Analyst", "Pat Advisor")


def test_genuine_client_stakeholder_resolves_as_client_owner():
    """Bug 1: explicit client-side org or role title still resolves cleanly."""
    cases = [
        Stakeholder(name="Dana Rivera", role="Director of Product", organization="InnFACT Advisors LLC"),
        Stakeholder(name="Dana Rivera", role="VP Engineering", organization="Client"),
        Stakeholder(name="Dana Rivera", role="Product Owner", organization=""),
        Stakeholder(name="Dana Rivera", role="Client Sponsor", organization=""),
        Stakeholder(name="Dana Rivera", role="PO", organization=""),
    ]
    for client_st in cases:
        baseline = _innfact_tm_baseline(
            stakeholders=[
                Stakeholder(name="James Mora", role="PMO Lead", organization="Toptal"),
                client_st,
            ],
        )
        s15 = build_slide15_model(baseline)
        assert all(step.owner == "Dana Rivera" for step in s15.next_steps)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Provide PRD and source files by end of business day 2.", "End of business day 2"),
        ("Confirm decisions by the end of the seventh business day.", "End of business day 7"),
        ("Provide access by the end of the second business day.", "End of business day 2"),
        ("Confirm scope at the Kickoff Workshop.", "At Kickoff Workshop"),
        ("Return Sign-Off within ten (10) business days following Final Readout.", "Within 10 business days"),
        ("Submit final inputs by January 15, 2027.", "By January 15, 2027"),
        ("Confirm stakeholder list.", None),
    ],
)
def test_extract_stated_due_parses_real_deadlines(text: str, expected):
    assert _extract_stated_due(text) == expected


@pytest.mark.parametrize("contract_type", ["Time and Materials", "Fixed Bid"])
def test_non_programmatic_never_emits_sprint_due_dates(contract_type: str):
    """Bug 2: Fixed-Bid and T&M must never emit 'Sprint' terms and must trace due labels to stated deadlines."""
    baseline = _innfact_tm_baseline(contract_type=contract_type)
    baseline.sow_interpretation.customer_obligations.append(
        "Confirm stakeholder escalation contact list."
    )

    s15 = build_slide15_model(baseline)
    g19 = build_slide19_model(baseline)

    for model in (s15, g19):
        assert len(model.next_steps) == 4
        assert all("sprint" not in step.due.lower() for step in model.next_steps)
        assert model.next_steps[0].due == "End of business day 2"
        assert model.next_steps[0].due_source == "extracted"
        assert model.next_steps[1].due == "At Kickoff Workshop"
        assert model.next_steps[1].due_source == "extracted"
        assert model.next_steps[2].due == "End of business day 7"
        assert model.next_steps[2].due_source == "extracted"
        assert model.next_steps[3].due == "TBD"
        assert model.next_steps[3].due_source == "tbd"


def test_unassigned_role_placeholders_gate_sprint_terminology():
    """Bug 2: unassigned role placeholders only use 'Sprint 1 Day 1' when is_programmatic is True."""
    tm = _innfact_tm_baseline(contract_type="Time and Materials")
    tm.sow_interpretation.customer_obligations = []
    tm.dependencies_assumptions = []
    tm_s15 = build_slide15_model(tm)
    assert all(step.due == "TBD" and step.due_source == "tbd" for step in tm_s15.next_steps)

    prog = _innfact_tm_baseline(contract_type="Programmatic")
    prog.sow_interpretation.customer_obligations = []
    prog.dependencies_assumptions = []
    prog_s15 = build_slide15_model(prog)
    assert all(step.due == "Sprint 1 Day 1" and step.due_source == "synthetic_default" for step in prog_s15.next_steps)


def test_both_exported_innfact_decks_render_clean_next_steps_table(tmp_path: Path):
    """End-to-end PPTX check: Client Slide 15 and Governance Next Steps slide match and pass all criteria."""
    baseline = _innfact_tm_baseline()
    wb = build_workbook_model(baseline, start_date=date(2027, 1, 4))

    c_res = export_client_deck(baseline, tmp_path / "client", wb=wb)
    g_res = export_governance_deck(baseline, tmp_path / "gov", wb=wb)

    c_prs = pptx.Presentation(str(c_res.file_path))
    c_tbl = next(sh.table for sh in c_prs.slides[14].shapes if sh.has_table)

    g_prs = pptx.Presentation(str(g_res.file_path))
    g_next_slide = next(
        s for s in g_prs.slides
        if any(sh.has_table for sh in s.shapes)
        and any("next steps" in (sh.text_frame.text or "").lower() for sh in s.shapes if sh.has_text_frame)
    )
    g_tbl = next(sh.table for sh in g_next_slide.shapes if sh.has_table)

    expected_rows = [
        ("InnFACT Advisors LLC", "End of business day 2"),
        ("InnFACT Advisors LLC", "At Kickoff Workshop"),
        ("InnFACT Advisors LLC", "End of business day 7"),
        ("InnFACT Advisors LLC", "End of business day 2"),
    ]
    for label, tbl in (("client", c_tbl), ("governance", g_tbl)):
        assert len(tbl.rows) == 5, f"{label} expected header + 4 rows"
        for idx, (exp_owner, exp_due) in enumerate(expected_rows, start=1):
            owner = tbl.rows[idx].cells[0].text.strip()
            due = tbl.rows[idx].cells[2].text.strip()
            assert owner == exp_owner, f"{label} row {idx} owner mismatch: {owner!r}"
            assert "James Mora" not in owner
            assert due == exp_due, f"{label} row {idx} due mismatch: {due!r}"
            assert "sprint" not in due.lower()
