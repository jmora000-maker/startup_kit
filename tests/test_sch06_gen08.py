"""Regression tests for SCH-06 (curated RAID Log + Questions Log tab) and GEN-08 (Section filter)."""

from datetime import date
from pathlib import Path

import openpyxl
import pytest

from src.core.models import (
    CharterExtraction,
    ContractAmbiguityItem,
    ContractConflictsExtraction,
    Deliverable,
    DeliverablesExtraction,
    Milestone,
    MilestonesExtraction,
    ProjectStartupCharter,
    QuestionsExtraction,
    RAIDExtraction,
    RiskAssumption,
    SourceReference,
    StartupKitBaseline,
)
from src.generators.pmo_workbook.builder import build_workbook_model
from src.generators.pmo_workbook.writer import write_workbook
from src.llm.aggregator import BaselineAggregator
from src.llm.prompts import QUESTIONS_PROMPT, RAID_PROMPT


def test_sch06_raid_prompt_excludes_financial_and_post_completion():
    """SCH-06: RAID_PROMPT explicitly forbids financial/commercial and post-completion/next-phase items."""
    assert "Do NOT extract financial or commercial content" in RAID_PROMPT
    assert "fees, billing rates, pricing, prepayment terms" in RAID_PROMPT
    assert "discovery/fee credits, cost estimates, or not-to-exceed caps" in RAID_PROMPT
    assert "Do NOT extract content about the post-completion Acceptance Period process" in RAID_PROMPT
    assert "setting up/contracting the next phase" in RAID_PROMPT


def test_sch08_raid_prompt_excludes_staffing_and_contractual_employment():
    """SCH-08: RAID_PROMPT explicitly forbids staffing/contractual-employment content."""
    assert "Do NOT extract staffing or contractual-employment content" in RAID_PROMPT
    assert "buyout clauses, non-solicitation provisions" in RAID_PROMPT
    assert "Toptal's contractual relationship with its own talent" in RAID_PROMPT
    assert "out of scope for a delivery-execution RAID log" in RAID_PROMPT


def test_sch06_questions_prompt_excludes_cross_document_discrepancies():
    """SCH-06: QUESTIONS_PROMPT forbids questions resolving SOW-vs-other-document discrepancies."""
    assert "discrepancy or inconsistency between this SOW and any other source document" in QUESTIONS_PROMPT
    assert "contract-interpretation matter for the PMO" in QUESTIONS_PROMPT
    assert "even if no other source document besides the SOW had ever been provided" in QUESTIONS_PROMPT


def test_gen08_aggregator_filters_section_citations_in_contract_ambiguity_check():
    """GEN-08: aggregator skips Section/Clause citations in contract_ambiguities while keeping real work items."""
    src_ok = SourceReference(document_name="SOW.pdf", clause_or_slide="Sec 1", confidence_score=0.95)
    charter_ext = CharterExtraction(
        project_name="InnFACT Test",
        client_name="InnFACT",
        governance_tier="Partnered",
    )
    deliverables_ext = DeliverablesExtraction(
        deliverables=[
            Deliverable(
                id="DEL-01",
                name="Discovery Report",
                description="Produce discovery report.",
                owner="Unassigned",
                acceptance_criteria=[],
                sow_reference="WO-01",
                source_reference=SourceReference(document_name="SOW.pdf", clause_or_slide="3.1", confidence_score=0.5),
            )
        ]
    )
    milestones_ext = MilestonesExtraction(
        milestones=[
            Milestone(
                id="M1",
                description="Phase 1 Delivery",
                external_date=date(2027, 1, 6),
                internal_buffer_date=None,
                source_reference=SourceReference(document_name="SOW.pdf", clause_or_slide="Sec 2", confidence_score=0.6),
            )
        ]
    )
    raid_ext = RAIDExtraction(
        items=[
            RiskAssumption(
                id="R-01",
                type="Risk",
                description="Delayed API access could slip delivery.",
                owner="Client IT",
                status="Open",
                source_reference=SourceReference(document_name="SOW.pdf", clause_or_slide="Sec 4", confidence_score=0.55),
            )
        ]
    )
    questions_ext = QuestionsExtraction(
        open_questions=["Who is the client contact for environment provisioning?"]
    )
    conflicts_ext = ContractConflictsExtraction(
        ambiguities=[
            ContractAmbiguityItem(
                anomaly_id="AMB-01",
                category="Scope Contradiction",
                conflicting_clauses="Section 3.1 conflicts with sales deck slide 4 on WO-99.",
                risk_impact="Scope confusion.",
                recommended_clarification="Confirm whether WO-99 is in scope.",
            )
        ]
    )

    agg = BaselineAggregator()
    baseline = agg.aggregate(
        charter=charter_ext,
        deliverables_ext=deliverables_ext,
        milestones_ext=milestones_ext,
        raid_ext=raid_ext,
        questions_ext=questions_ext,
        conflicts_ext=conflicts_ext,
        sow_awarded_date=date(2027, 1, 4),
    )

    # GEN-08: No empty-string work item question from "Section 3.1"
    assert not any("work item ''" in q for q in baseline.open_questions)
    # Real unmapped reference WO-99 IS still captured for Fact Review / internal use
    assert any("WO-99" in q and "AMB-01" in q for q in baseline.open_questions)
    # Deterministic add_question() calls are preserved in baseline.open_questions
    assert any("missing explicit acceptance criteria" in q for q in baseline.open_questions)
    assert any("owner is unassigned" in q for q in baseline.open_questions)
    assert any("[Low Confidence:" in q for q in baseline.open_questions)
    assert any("internal buffer" in q for q in baseline.open_questions)
    # Contract ambiguity itself is preserved on baseline
    assert len(baseline.contract_ambiguities) == 1


def test_sch06_workbook_splits_questions_log_and_excludes_internal_items(tmp_path: Path):
    """SCH-06: RAID Log excludes ambiguities/questions; Questions Log contains only genuine client questions."""
    baseline = StartupKitBaseline(
        project_name="InnFACT Discovery",
        charter=ProjectStartupCharter(project_name="InnFACT Discovery", client_name="InnFACT", governance_tier="Partnered"),
        sow_awarded_date=date(2027, 1, 4),
        award_date_source="stated",
        deliverables=[
            Deliverable(
                id="DEL-01",
                name="Discovery Report",
                description="Produce discovery report.",
                owner="Talent PM",
                acceptance_criteria=["Approved by client sponsor"],
                sow_reference="WO-01",
            )
        ],
        milestones=[
            Milestone(
                id="M1",
                description="Phase 1 - Discovery",
                external_date=date(2027, 1, 22),
                internal_buffer_date=date(2027, 1, 15),
            )
        ],
        raid_items=[
            RiskAssumption(
                id="R-01",
                type="Risk",
                description="Delayed data warehouse access may impact discovery schedule.",
                category="Delivery Risk",
                owner="Client IT",
                status="Open",
            )
        ],
        contract_ambiguities=[
            ContractAmbiguityItem(
                anomaly_id="AMB-01",
                category="Scope Contradiction",
                conflicting_clauses="SOW Section 3.1 vs Sales Deck slide 4.",
                risk_impact="Contract mismatch.",
                recommended_clarification="Escalate to PMO.",
            )
        ],
        open_questions=[
            "Who is the client contact for environment provisioning?",
            "What data retention window applies to the staging environment?",
            "Deliverable 'DEL-01: Produce discovery report.' is missing explicit acceptance criteria. [CONFIRMATION REQUIRED]",
            "Deliverable 'DEL-01: Produce discovery report.' owner is unassigned. [CONFIRMATION REQUIRED]",
            "[Low Confidence: 0.50] Review deliverable 'DEL-01' scope and acceptance criteria.",
            "[Low Confidence: 0.60] Review milestone 'M1' target delivery date.",
            "[Low Confidence: 0.55] Review Risk 'Delayed data access.'.",
            "Confirm committed external completion date for M1. [CONFIRMATION REQUIRED]",
            "Milestone M1 internal buffer (2026-12-30 = 2027-01-06 - 7d) falls earlier than project start/award date (2027-01-04). Internal buffer left unset; confirm target buffer date. [CONFIRMATION REQUIRED]",
            "project baseline work item 'WO-99' cited in contract ambiguity AMB-01 is not mapped to any baseline deliverable. [CONFIRMATION REQUIRED]",
            "Delivery Manager role is unassigned. [CONFIRMATION REQUIRED]",
        ],
    )

    model = build_workbook_model(baseline, start_date=date(2027, 1, 4))

    # Underlying baseline data is untouched
    assert len(baseline.contract_ambiguities) == 1

    # RAID Log has only genuine delivery RAID items — no Contract Clarifications or Open Questions
    assert len(model.raid_rows) == 1
    assert model.raid_rows[0].source_id == "R-01"
    assert all(r.category not in ("Contract Clarification", "Open Question") for r in model.raid_rows)
    assert all(r.source != "Baseline - Contract Clarifications" for r in model.raid_rows)
    assert all(r.source != "Baseline - Open Questions" for r in model.raid_rows)

    # Questions Log has ONLY the 2 genuine client-facing questions
    assert len(model.question_rows) == 2
    q_texts = [q.description for q in model.question_rows]
    assert q_texts == [
        "Who is the client contact for environment provisioning?",
        "What data retention window applies to the staging environment?",
    ]
    assert [q.question_id for q in model.question_rows] == ["Q-01", "Q-02"]

    # Traceability reconciles both tabs cleanly
    assert model.traceability["RAID items"]["in_baseline"] == 1
    assert model.traceability["RAID items"]["in_workbook"] == 1
    assert model.traceability["RAID items"]["missing_ids"] == []
    assert model.traceability["Open questions"]["in_baseline"] == 2
    assert model.traceability["Open questions"]["in_workbook"] == 2
    assert model.traceability["Open questions"]["missing_ids"] == []

    # Excel output check
    out_path = tmp_path / "workbook.xlsx"
    write_workbook(model, out_path)
    wb = openpyxl.load_workbook(out_path)
    assert wb.sheetnames == ["Project Schedule", "WBS", "RAID Log", "Questions Log", "_Lists"]

    q_ws = wb["Questions Log"]
    assert q_ws["A5"].value == "Question ID"
    assert q_ws["B5"].value == "Question"
    assert q_ws["B6"].value == "Who is the client contact for environment provisioning?"
    assert q_ws["B7"].value == "What data retention window applies to the staging environment?"
    assert q_ws["B8"].value is None

    # List_RAID_Categories dropdown no longer includes Contract Clarification or Open Question
    lists_ws = wb["_Lists"]
    raid_categories = [
        lists_ws.cell(row=r, column=4).value
        for r in range(1, lists_ws.max_row + 1)
        if lists_ws.cell(row=r, column=4).value is not None
    ]
    assert "Contract Clarification" not in raid_categories
    assert "Open Question" not in raid_categories
    assert "Delivery Risk" in raid_categories
    assert "Technical Dependency" in raid_categories
