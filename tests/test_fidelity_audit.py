"""BAS-12: Tests for extraction-fidelity audit (src/llm/fidelity_audit.py)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from src.core.models import (
    CommercialGuardrail,
    Deliverable,
    ExtractedDocument,
    Milestone,
    StartupKitBaseline,
)
from src.llm.fidelity_audit import (
    DEFAULT_AMOUNT_TOLERANCE_PCT,
    PROVENANCE_GROUNDED_SUPPORTING,
    PROVENANCE_SUPPORTING_CONFLICTS_SOW,
    PROVENANCE_UNGROUNDED,
    audit_extraction_fidelity,
    build_source_claim_index,
    format_fidelity_escalation_notes,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _doc(text: str, role: str = "sow", name: str = "source.txt") -> ExtractedDocument:
    # Pad short synthetic snippets so they exceed MIN_CORPUS_CHARS.
    padded = text if len(text) >= 120 else f"{text} " + ("Standard engagement terms apply. " * 4)
    return ExtractedDocument(
        file_path=Path(name),
        file_name=name,
        file_type="txt",
        text_content=padded,
        metadata={"document_role": role},
    )


def _baseline(**kwargs) -> StartupKitBaseline:
    return StartupKitBaseline(project_name="Test Project", **kwargs)


def test_default_tolerance_constant():
    assert DEFAULT_AMOUNT_TOLERANCE_PCT == 0.07


def test_empty_corpus_skips_audit():
    bl = _baseline(
        commercial_guardrails=CommercialGuardrail(budget_baseline="Total cap is $99,999 with 42% margin.")
    )
    assert audit_extraction_fidelity(bl, []) == []


def test_incomplete_corpus_emits_single_warning():
    tiny_doc = ExtractedDocument(
        file_path=Path("tiny.txt"),
        file_name="tiny.txt",
        file_type="txt",
        text_content="Short text.",
        metadata={"document_role": "sow"},
    )
    bl = _baseline(
        commercial_guardrails=CommercialGuardrail(budget_baseline="Cap $50,000.")
    )
    findings = audit_extraction_fidelity(bl, [tiny_doc])
    assert len(findings) == 1
    assert findings[0].invariant_id == "BAS-12"
    assert findings[0].severity == "warning"
    assert "[corpus_incomplete]" in findings[0].message


def test_currency_normalization_and_tolerance_band():
    # Covers $21,000 vs 21000.00 (exact) and $1,000/month vs ≈$1,054/mo (-5.12%, within ±7%)
    # plus Smart Home negative case: $13,838 vs $12,580 (+10.00%, outside ±7%)
    sow = _doc(
        "Total not-to-exceed fee is USD 21000.00. Monthly hosting estimate is ≈$1,054/mo. "
        "Weekly retainer fee is $12,580 per week."
    )
    bl = _baseline(
        commercial_guardrails=CommercialGuardrail(
            budget_baseline="Cap is $21,000 total; monthly hosting is $1,000/month; weekly fee is $12,580 per week.",
            escalation_threshold="Escalate if weekly spend hits $13,838.",
        )
    )
    findings = audit_extraction_fidelity(bl, [sow])
    assert len(findings) == 1
    assert findings[0].field_path == "commercial_guardrails.escalation_threshold"
    assert findings[0].found == "$13,838"
    assert f"[{PROVENANCE_UNGROUNDED}]" in findings[0].message


def test_percent_word_number_and_range_exact_match():
    sow = _doc("Client agrees to Fifty percent prepayment upon signature. Delivery completes December 31, 2026.")
    bl = _baseline(
        commercial_guardrails=CommercialGuardrail(
            billing_consumption_assumption="Requires 50% prepayment on signing.",
            escalation_threshold="Escalate at 80-90% of budget burn.",
        )
    )
    findings = audit_extraction_fidelity(bl, [sow])
    assert len(findings) == 1
    assert findings[0].found == "80-90%"
    assert f"[{PROVENANCE_UNGROUNDED}]" in findings[0].message


def test_duration_word_number_and_category_isolation():
    sow = _doc(
        "Client review window is three business days after submission of each deliverable. "
        "Final acceptance window is ten (10) business days."
    )
    bl = _baseline(
        deliverables=[
            Deliverable(
                id="DEL-01",
                name="Design",
                description="Architecture",
                review_window="3 days",
                rejection_rework_path="Rework within 3 weeks",
            ),
            Deliverable(
                id="DEL-02",
                name="Build",
                description="Implementation",
                review_window="10 business days",
                rejection_rework_path="",
            ),
        ]
    )
    findings = audit_extraction_fidelity(bl, [sow])
    # "3 days" matches "three business days"; "10 business days" matches "ten (10) business days";
    # "3 weeks" must NOT match "3 days".
    assert len(findings) == 1
    assert findings[0].field_path == "deliverables[0].rejection_rework_path"
    assert findings[0].found == "3 weeks"


def test_date_format_normalization_and_internal_buffer_skipped():
    sow = _doc("Estimated completion date is Dec 31, 2026. Kickoff date is 11/16/2026.")
    bl = _baseline(
        sow_awarded_date=date(2026, 11, 16),
        milestones=[
            Milestone(
                id="MS-01",
                name="Final Delivery",
                external_date=date(2026, 12, 31),
                internal_buffer_date=date(2026, 12, 20),  # derived buffer — must be skipped
            ),
            Milestone(
                id="MS-02",
                name="Off-by-one",
                external_date=date(2026, 12, 30),  # exact date match required — must flag
            ),
        ],
    )
    findings = audit_extraction_fidelity(bl, [sow])
    assert len(findings) == 1
    assert findings[0].field_path == "milestones[1].external_date"
    assert findings[0].found == "2026-12-30"


def test_skips_model_defaults_placeholders_and_zero_dollars():
    sow = _doc("This is a generic Statement of Work with standard consulting terms and no specific thresholds.")
    bl = _baseline(
        commercial_guardrails=CommercialGuardrail(
            # default variance_indicator is "Green (<5% variance)" — must be skipped
            budget_baseline="[CONFIRMATION REQUIRED: total contract value]",
            contract_type_implication="No cost impact ($0) for clarifications.",
        )
    )
    assert audit_extraction_fidelity(bl, [sow]) == []


def test_all_four_provenance_outcomes():
    sow = _doc(
        "Primary Statement of Work: Total NTE cap is $21,000. Prepayment is 50%. "
        "Completion deadline is December 31, 2026. Acceptance review window is 5 business days.",
        role="sow",
        name="signed_sow.pdf",
    )
    supporting = _doc(
        "Sales Kickoff Deck: Total NTE cap is $25,000. Prepayment is 25%. "
        "Completion deadline is December 15, 2026. Acceptance review window is 10 business days. "
        "Planned team ramp is 2 sprints. Optional training add-on fee is $3,000 per month.",
        role="supporting",
        name="kickoff_deck.pptx",
    )

    index = build_source_claim_index([sow, supporting])
    assert index.has_primary and index.has_supporting
    assert index.corpus_roles == ["sow", "supporting"]

    bl = _baseline(
        commercial_guardrails=CommercialGuardrail(
            # grounded_primary ($21,000, 50%) — no finding
            billing_consumption_assumption="Total cap $21,000 with 50% prepayment.",
            # grounded_supporting ($3,000 per month — SOW is silent on monthly fee) — warning
            staffing_assumption="Optional training add-on is $3,000 per month.",
            # grounded_supporting_but_conflicts_with_sow ($25,000 vs SOW $21,000) — error
            budget_baseline="Total NTE cap is $25,000.",
            # grounded_supporting_but_conflicts_with_sow (25% vs SOW 50%) — error
            commercial_exposure_note="Requires 25% prepayment.",
            # ungrounded ($99,000) — warning
            escalation_threshold="Escalate if spend reaches $99,000.",
        ),
        deliverables=[
            Deliverable(
                id="DEL-01",
                name="API",
                description="Backend",
                # grounded_supporting_but_conflicts_with_sow (10 business days vs SOW 5 business days) — error
                review_window="10 business days",
                # grounded_supporting (2 sprints — SOW is silent on sprints) — warning
                rejection_rework_path="Completed within 2 sprints",
            )
        ],
    )

    findings = audit_extraction_fidelity(bl, [sow, supporting])
    by_found = {f.found: f for f in findings}

    # 1. grounded_primary: absent from findings
    assert "$21,000" not in by_found
    assert "50%" not in by_found

    # 2. grounded_supporting (SOW silent): warning
    assert "$3,000 per month" in by_found
    assert by_found["$3,000 per month"].severity == "warning"
    assert f"[{PROVENANCE_GROUNDED_SUPPORTING}]" in by_found["$3,000 per month"].message

    assert "2 sprints" in by_found
    assert by_found["2 sprints"].severity == "warning"
    assert f"[{PROVENANCE_GROUNDED_SUPPORTING}]" in by_found["2 sprints"].message

    # 3. grounded_supporting_but_conflicts_with_sow: error (higher severity)
    for conflicting_val, expected_sow in [
        ("$25,000", "$21,000"),
        ("25%", "50%"),
        ("10 business days", "5 business days"),
    ]:
        f = by_found[conflicting_val]
        assert f.severity == "error"
        assert f"[{PROVENANCE_SUPPORTING_CONFLICTS_SOW}]" in f.message
        assert f.expected == expected_sow

    # 4. ungrounded: warning
    assert "$99,000" in by_found
    assert by_found["$99,000"].severity == "warning"
    assert f"[{PROVENANCE_UNGROUNDED}]" in by_found["$99,000"].message

    # Formatter distinguishes ERROR vs WARNING clearly
    notes = format_fidelity_escalation_notes(findings)
    assert any(n.startswith("ERROR (SOW conflict):") for n in notes)
    assert any(n.startswith("WARNING (extraction fidelity):") for n in notes)


def test_supporting_date_conflict_with_sow():
    sow = _doc("Project completion deadline is December 31, 2026 under this SOW.", role="sow")
    supporting = _doc("Deck notes project completion deadline is December 15, 2026.", role="supporting")
    bl = _baseline(
        milestones=[Milestone(id="MS-01", name="Completion deadline", external_date=date(2026, 12, 15))]
    )
    findings = audit_extraction_fidelity(bl, [sow, supporting])
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert f"[{PROVENANCE_SUPPORTING_CONFLICTS_SOW}]" in findings[0].message


def test_regression_innfact_cached_fixture_catches_invented_90_and_10_pct():
    fixture_path = (
        REPO_ROOT
        / "tests"
        / "fixtures"
        / "llm_cache"
        / "ee1315cf694e7a04612a6cd2345eccce1c88662cc83cbfce084c92743733db48.json"
    )
    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    sow_doc = _doc(data["prompt"], role="sow", name="innfact_sow.txt")
    cg_resp = data["response"]["commercial_guardrails"]
    bl = _baseline(
        commercial_guardrails=CommercialGuardrail(
            **{k: v for k, v in cg_resp.items() if k in CommercialGuardrail.model_fields}
        )
    )

    findings = audit_extraction_fidelity(bl, [sow_doc])
    pct_findings = [
        f for f in findings if f.field_path == "commercial_guardrails.escalation_threshold" and "%" in (f.found or "")
    ]
    found_pcts = {f.found for f in pct_findings}
    assert "90%" in found_pcts
    assert "10%" in found_pcts
    assert all(f"[{PROVENANCE_UNGROUNDED}]" in f.message for f in pct_findings)

    # All genuine InnFACT dollar amounts ($21,000, $10,500, $108, $123, $138, $200) must pass cleanly.
    flagged_currencies = {f.found for f in findings if (f.found or "").startswith("$")}
    assert flagged_currencies == set()
