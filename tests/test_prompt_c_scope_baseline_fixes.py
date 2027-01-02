"""Unit and integration tests for Prompt C (Scope Baseline Bugs 6 and 7).

- Bug 6: Customer obligations matching COMMERCIAL_EXCLUSION_REGEX are dropped completely from Table 1 Row 5.
- Bug 7: Table 1 Row 6 ('Commercial Controls & Governance') and Table 3 ('Decision Rules & Commercial Controls')
  are removed from talent-facing output across all three contract-type variants.
- Table 4 ('Scope Classification Guide') remains present and unchanged.
"""

from datetime import date
from pathlib import Path
import re

import docx
import pytest

from src.core.models import (
    AWARD_DATE_SOURCE_STATED,
    CommercialGuardrail,
    Deliverable,
    DependencyAssumptionItem,
    Milestone,
    ProjectStartupCharter,
    SOWInterpretationSummary,
    StartupKitBaseline,
)
from src.generators.formatting import COMMERCIAL_EXCLUSION_REGEX
from src.generators.scope_baseline import (
    build_scope_baseline_document,
    export_scope_baseline,
    validate_rendered_scope_baseline_docx,
)
from src.generators.scope_baseline.templates import build_table4_classification_guide_rows


_DOLLAR_FIGURE_RE = re.compile(r"\$\s*\d+(?:,\d{3})*(?:\.\d+)?")


def _innfact_scope_baseline_input(contract_type: str = "Time and Materials") -> StartupKitBaseline:
    """InnFACT Advisors fixture with prepayment obligation and $21,000 NTE cap in commercial guardrails."""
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
            project_purpose="Deliver actionable product discovery findings and prioritized MVP roadmap for Portfolio Intelligence.",
            problem_statement="Stakeholders lack a unified discovery baseline across portfolio intelligence dashboards.",
            high_level_scope=["Portfolio Intelligence dashboard discovery", "MVP roadmap synthesis"],
            exclusions=["Production software engineering and deployment"],
            delivery_manager="Jordan Delivery",
            talent_pm="Taylor Talent",
            pmo_lead="James Mora",
        ),
        milestones=[
            Milestone(id="M1", description="Final Readout", external_date=date(2027, 1, 15)),
        ],
        deliverables=[
            Deliverable(
                id="DEL-01",
                name="Portfolio Intelligence Product Discovery Report",
                description="Discovery findings, prioritized dashboard recommendations, and MVP roadmap.",
                owner="Delivery Manager",
                acceptance_criteria="Delivered and walked through during Final Readout.",
                evidence_required="Signed discovery report and readout deck.",
            ),
        ],
        dependencies_assumptions=[
            DependencyAssumptionItem(
                id="DEP-01",
                type="Dependency",
                description="Provide access to existing dashboard repository and PRD before kickoff.",
                owner="Client",
            ),
        ],
        sow_interpretation=SOWInterpretationSummary(
            customer_obligations=[
                "Pay the 50% prepayment ($10,500) before the start date.",
                "Provide timely stakeholder feedback and design access for discovery workshops.",
                "Confirm prepayment status prior to project mobilization.",
            ],
        ),
        commercial_guardrails=CommercialGuardrail(
            approved_work_rule="Total engagement spend is capped at $21,000 NTE ceiling.",
            change_control_trigger="Any work exceeding the $21,000 NTE cap requires written approval.",
            escalation_threshold="Escalate before spend reaches the $21,000 NTE cap.",
            budget_baseline="$21,000 NTE",
        ),
        backlog_seed=[],
        communications_plan=[],
        raid_items=[],
    )


def _extract_full_docx_text(docx_path: Path) -> str:
    doc = docx.Document(str(docx_path))
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.append(cell.text)
    for section in doc.sections:
        for p in section.footer.paragraphs:
            parts.append(p.text)
    return "\n".join(parts)


@pytest.mark.parametrize("variant", ["Fixed Bid", "Time and Materials", "Programmatic"])
def test_bug6_commercial_customer_obligations_dropped_all_variants(variant: str, tmp_path: Path):
    """Bug 6: customer_obligations matching COMMERCIAL_EXCLUSION_REGEX never appear in Table 1 Row 5."""
    baseline = _innfact_scope_baseline_input(contract_type=variant)
    commercial_obs = [
        cob for cob in baseline.sow_interpretation.customer_obligations
        if COMMERCIAL_EXCLUSION_REGEX.search(cob)
    ]
    assert len(commercial_obs) == 2

    res = export_scope_baseline(baseline, tmp_path / variant.replace(" ", "_"), llm_client=None)
    full_text = _extract_full_docx_text(res.file_path)

    # Commercial obligations dropped completely (not partially scrubbed)
    assert "prepayment" not in full_text.lower()
    assert "$10,500" not in full_text
    assert "Pay the 50%" not in full_text

    # Non-commercial obligation preserved verbatim
    assert "Provide timely stakeholder feedback and design access for discovery workshops." in full_text


@pytest.mark.parametrize("variant", ["Fixed Bid", "Time and Materials", "Programmatic"])
def test_bug7_row6_and_table3_removed_and_no_dangling_refs_all_variants(variant: str, tmp_path: Path):
    """Bug 7: Row 6 and Table 3 are absent across all 3 contract variants; Table 4 remains unchanged."""
    baseline = _innfact_scope_baseline_input(contract_type=variant)
    doc_model = build_scope_baseline_document(baseline, llm_client=None)

    assert len(doc_model.table1_summary) == 5
    assert all(r.dimension != "Commercial Controls & Governance" for r in doc_model.table1_summary)
    assert doc_model.table3_decision_rules == []
    assert doc_model.table4_classification_guide == build_table4_classification_guide_rows(baseline, variant)

    res = export_scope_baseline(baseline, tmp_path / variant.replace(" ", "_"), llm_client=None)
    assert res.tables_count == 4
    assert validate_rendered_scope_baseline_docx(doc_model, res.file_path) == []

    doc = docx.Document(str(res.file_path))
    assert len(doc.tables) == 5  # 1 callout + Tables 1, 2, 4, 5
    assert len(doc.tables[1].rows) == 6  # header + 5 data rows (no Row 6)

    full_text = _extract_full_docx_text(res.file_path)
    assert "Commercial Controls & Governance" not in full_text
    assert "Decision Rules & Commercial Controls" not in full_text
    assert "3. Decision Rules" not in full_text
    assert "Table 3" not in full_text
    assert "Section 5" not in full_text
    assert "$21,000" not in full_text
    assert "prepayment" not in full_text.lower()
    headings = [p.text.strip() for p in doc.paragraphs if re.match(r"^\d+\.", p.text.strip())]
    assert headings == [
        "1. Scope Baseline Summary",
        "2. Change Decision Matrix",
        "3. Scope Classification Guide",
        "4. Practical Example Decisions",
    ]
    if variant == "Time and Materials":
        assert not _DOLLAR_FIGURE_RE.search(full_text), (
            f"Unexpected dollar figure in T&M Scope Baseline: {_DOLLAR_FIGURE_RE.findall(full_text)}"
        )


def test_table5_commercial_safety_net_scrubs_and_drops():
    """Prompt C follow-up Fix 2: Table 5 post-processing scrubs dollar/NTE/billing clauses or drops incoherent rows."""
    from src.generators.scope_baseline.builder import (
        TABLE5_COMMERCIAL_EXCLUSION_REGEX,
        scrub_table5_commercial_content,
    )
    from src.generators.scope_baseline.models import PracticalDecisionExample

    examples = [
        # Clean row stays intact
        PracticalDecisionExample(
            classification="Clarification",
            scenario_description="Client clarifies naming conventions for DEL-01 Discovery Report deliverables.",
            analysis="Refinement stays within authorized deliverable boundaries without altering milestone dates.",
            resolution_and_governance="Talent PM leads resolution and logs the agreed naming standard in the Decision Log.",
        ),
        # Scrubbable row: commercial clause is stripped while coherent prose survives
        PracticalDecisionExample(
            classification="Reprioritization",
            scenario_description="Client requests reordering dashboard items inside DEL-01. Prepayment of $10,500 is due before kickoff.",
            analysis="Work items stay within the authorized delivery envelope without adding new scope.",
            resolution_and_governance="Talent PM leads task resequencing with the client; Delivery Manager confirms schedule alignment.",
        ),
        # Incoherent-after-scrub row: entire field is commercial -> row must be dropped completely
        PracticalDecisionExample(
            classification="Expansion",
            scenario_description="Spend exceeds the $21,000 NTE ceiling.",
            analysis="Requires a $21,000 NTE increase and Change Order billing milestone.",
            resolution_and_governance="Submit invoice for $21,000 NTE ceiling.",
        ),
        # Pure NTE reference in one field with scrubbable text
        PracticalDecisionExample(
            classification="Dependency Impact",
            scenario_description="Client delays API access for DEP-01 beyond the agreed target date.",
            analysis="Blocks engineering progress on DEL-01. Escalate before hitting the NTE ceiling.",
            resolution_and_governance="Talent PM pivots team to secondary tasks; Delivery Manager and PMO Lead coordinate schedule relief.",
        ),
    ]

    cleaned, dropped = scrub_table5_commercial_content(examples)
    assert dropped == 1
    assert [e.classification for e in cleaned] == ["Clarification", "Reprioritization", "Dependency Impact"]

    # Scrubbed Reprioritization row retains coherent non-commercial text
    reprio = next(e for e in cleaned if e.classification == "Reprioritization")
    assert "reordering dashboard items inside DEL-01" in reprio.scenario_description
    assert "$10,500" not in reprio.scenario_description
    assert "prepayment" not in reprio.scenario_description.lower()

    # Dependency Impact row scrubs NTE ceiling sentence cleanly
    dep = next(e for e in cleaned if e.classification == "Dependency Impact")
    assert "Blocks engineering progress on DEL-01" in dep.analysis
    assert "NTE" not in dep.analysis

    # Zero dollar figures or commercial-exclusion matches remain across all surviving rows
    for ex in cleaned:
        for val in (ex.scenario_description, ex.analysis, ex.resolution_and_governance):
            assert not _DOLLAR_FIGURE_RE.search(val)
            assert not TABLE5_COMMERCIAL_EXCLUSION_REGEX.search(val)


def test_table5_llm_synthesis_passes_through_commercial_safety_net():
    """Prompt C follow-up Fix 2: build_scope_baseline_document applies the safety net to LLM-synthesized Table 5 rows."""
    from src.generators.scope_baseline.builder import TABLE5_COMMERCIAL_EXCLUSION_REGEX
    from src.generators.scope_baseline.models import PracticalDecisionExample, ScopeBaselineTable5Extraction

    class _CommercialLeakingLLM:
        def generate_structured(self, prompt, schema, system_prompt=None):
            return ScopeBaselineTable5Extraction(
                examples=[
                    PracticalDecisionExample(
                        classification="Clarification",
                        scenario_description="Client requests refining chart labels inside DEL-01 Portfolio Intelligence Product Discovery Report.",
                        analysis="Fits within authorized DEL-01 scope. Total spend is capped at $21,000 NTE ceiling.",
                        resolution_and_governance="Talent PM leads resolution and updates criteria (Delivery Manager supporting); PMO Lead informed.",
                    ),
                    PracticalDecisionExample(
                        classification="Reprioritization",
                        scenario_description="Client asks to prioritize MVP roadmap synthesis ahead of dashboard wireframes in DEL-01.",
                        analysis="Reordering work inside DEL-01 keeps total scope unchanged within the agreed delivery window.",
                        resolution_and_governance="Talent PM leads reprioritization with Client (Delivery Manager supporting); PMO Lead informed.",
                    ),
                    PracticalDecisionExample(
                        classification="Expansion",
                        scenario_description="Client requests adding Production software engineering and deployment beyond DEL-01 exclusions.",
                        analysis="Requested work is explicitly excluded from authorized scope. Requires $21,000 NTE increase.",
                        resolution_and_governance="Talent PM triggers escalation and halts out-of-scope work; Delivery Manager and PMO Lead draft formal scope amendment.",
                    ),
                    PracticalDecisionExample(
                        classification="Dependency Impact",
                        scenario_description="Client delays DEP-01 dashboard repository and PRD access prior to discovery kickoff.",
                        analysis="Delayed access blocks discovery workshops for DEL-01 and shifts downstream readout readiness.",
                        resolution_and_governance="Talent PM triggers blocker escalation and pivots team; Delivery Manager and PMO Lead agree schedule relief with Client.",
                    ),
                ]
            )

    baseline = _innfact_scope_baseline_input(contract_type="Time and Materials")
    doc_model = build_scope_baseline_document(baseline, llm_client=_CommercialLeakingLLM())

    assert len(doc_model.table5_examples) == 4
    for ex in doc_model.table5_examples:
        for val in (ex.scenario_description, ex.analysis, ex.resolution_and_governance):
            assert "$21,000" not in val
            assert "NTE" not in val
            assert not TABLE5_COMMERCIAL_EXCLUSION_REGEX.search(val)
