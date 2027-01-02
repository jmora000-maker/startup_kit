"""Unit and integration tests for DCK-04 shared numeric/date fact categorization & Client Deck tagging."""

from __future__ import annotations

from datetime import date
import logging
from pathlib import Path

import pptx
import pytest

from src.core.models import DependencyAssumptionItem, RiskAssumption
from src.generators.client_deck import (
    build_client_deck_model,
    check_client_deck_traceability,
    export_client_deck,
)
from src.generators.client_deck.builder import build_slide12_model, build_slide15_model
from src.generators.client_deck.fit import critique_condensed_text
from src.generators.deck_numeric_facts import (
    DeckNumericFacts,
    extract_deck_numeric_facts,
    format_sprint_cadence_title,
    validate_risk_target_dates,
)
from src.generators.governance_deck.builder import (
    _sanitize_acceptance_narrative,
    build_governance_deck_model,
    build_slide16_model,
)
from tests.deck_bundle import load_baseline


def test_deck_numeric_facts_extraction_and_no_flattened_union():
    """Verify DeckNumericFacts populates every dedicated bucket and exposes no day_counts union."""
    arc = load_baseline("arc_application_implementation")
    arc = arc.model_copy(
        update={
            "deliverables": [
                arc.deliverables[0].model_copy(
                    update={
                        "review_window": "5 business days",
                        "rejection_rework_path": "Supplier remediates defects within 4 business days (up to 2 attempts).",
                    }
                ),
                *arc.deliverables[1:],
            ],
            "dependencies_assumptions": [
                DependencyAssumptionItem(
                    id="DEP-99",
                    type="Dependency",
                    description="Client provisions sandbox environment with 3 business days lead time.",
                    status="Open",
                    required_validation_date=date(2027, 2, 10),
                ),
                *list(arc.dependencies_assumptions or []),
            ],
            "raid_items": [
                RiskAssumption(
                    id="RSK-99",
                    type="Risk",
                    category="Technical",
                    description="Legacy schema migration risk",
                    probability="High",
                    impact="High",
                    due_date=date(2027, 3, 15),
                ),
                *list(arc.raid_items or []),
            ],
            "charter": arc.charter.model_copy(
                update={
                    "solution_overview": "Deliver iteratively in three-week sprints with 30-day warranty support."
                }
            ),
        }
    )

    facts = extract_deck_numeric_facts(arc)
    assert isinstance(facts, DeckNumericFacts)
    assert not hasattr(facts, "day_counts")
    assert 5 in facts.milestone_acceptance_period_days
    assert 4 in facts.rework_remediation_days
    assert 3 in facts.prerequisite_lead_days
    assert 30 in facts.operational_warranty_days
    assert 2 in facts.attempt_counts
    assert facts.risk_due_dates["RSK-99"] == date(2027, 3, 15)
    assert facts.sprint_cadence_weeks == 3
    assert facts.milestone_target_dates
    assert facts.engagement_window_dates[1] == max(facts.milestone_target_dates.values())


def test_closed_fallback_rework_remediation_rejects_wrong_category():
    """DCK-04: rework_remediation validates strictly against rework_remediation_days (never warranty/acceptance)."""
    arc = load_baseline("arc_application_implementation")
    arc = arc.model_copy(
        update={
            "deliverables": [
                arc.deliverables[0].model_copy(
                    update={
                        "review_window": "5 business days",
                        "rejection_rework_path": "Supplier remediates defects within 4 business days.",
                    }
                ),
                *arc.deliverables[1:],
            ]
        }
    )
    facts = extract_deck_numeric_facts(arc)
    assert 30 in facts.operational_warranty_days
    assert 30 not in facts.rework_remediation_days
    assert 4 in facts.rework_remediation_days

    narrative = (
        "**Remediation:** Supplier must cure any reported defect within 30 business days.\n"
        "**Rework:** Supplier delivers corrected artifacts within 4 business days."
    )
    cleaned = _sanitize_acceptance_narrative(narrative, baseline=arc)
    assert "30 business days" not in cleaned
    assert "4 business days" in cleaned


def test_closed_fallback_prerequisites_rejects_wrong_category():
    """DCK-04: prerequisites_and_execution validates strictly against prerequisite_lead_days."""
    arc = load_baseline("arc_application_implementation")
    arc = arc.model_copy(
        update={
            "dependencies_assumptions": [
                DependencyAssumptionItem(
                    id="DEP-01",
                    type="Dependency",
                    description="Client grants VPN access with 2 business days lead time before Day 1.",
                    status="Open",
                ),
            ]
        }
    )
    facts = extract_deck_numeric_facts(arc)
    assert 30 in facts.operational_warranty_days
    assert 30 not in facts.prerequisite_lead_days
    assert 2 in facts.prerequisite_lead_days

    narrative = (
        "**Inputs ready:** Client completes environment provisioning within 30 business days.\n"
        "**Prerequisites:** Client provides VPN access within 2 business days."
    )
    cleaned = _sanitize_acceptance_narrative(narrative, baseline=arc)
    assert "30 business days" not in cleaned
    assert "2 business days" in cleaned


def test_ambiguous_claim_dropped_and_escalated_to_fact_review(caplog):
    """DCK-04: ambiguous day-count claims are dropped, logged with label & day values, and escalated."""
    arc = load_baseline("arc_application_implementation")
    arc = arc.model_copy(
        update={
            "sow_interpretation": arc.sow_interpretation.model_copy(
                update={
                    "acceptance_process_narrative": (
                        "**Submission:** Submit package for Milestone 1.\n"
                        "**Turnaround note:** Confirm alignment within 10 business days of kickoff.\n"
                        "**Review:** Client has 10 business days to evaluate deliverables."
                    )
                }
            )
        }
    )
    notes: list[str] = []
    with caplog.at_level(logging.WARNING):
        s16 = build_slide16_model(arc, escalation_notes=notes)

    assert "Turnaround note:" not in s16.narrative
    assert "10 business days of kickoff" not in s16.narrative
    assert "10 business days" in s16.narrative
    assert any("Turnaround note:" in n and "10" in n for n in notes)
    assert any(
        "Turnaround note:" in rec.message and "[10]" in rec.message
        for rec in caplog.records
    )

    # Also verify full GovernanceDeckModel surfaces it via condensation_escalation_notes
    gov_model = build_governance_deck_model(arc)
    assert any("DCK-04 dropped ambiguous" in n and "Turnaround note:" in n for n in gov_model.condensation_escalation_notes)


def test_client_deck_slide12_risk_date_validation_and_drift_detection(tmp_path: Path):
    """DCK-04: Slide 12 validator catches date drift and wrong-risk date reuse."""
    baseline = load_baseline("arc_genomics").model_copy(
        update={
            "raid_items": [
                RiskAssumption(
                    id="RSK-101",
                    type="Risk",
                    category="Technical",
                    description="API latency risk",
                    probability="High",
                    impact="High",
                    due_date=date(2027, 4, 1),
                ),
                RiskAssumption(
                    id="RSK-102",
                    type="Risk",
                    category="Schedule",
                    description="Vendor onboarding delay",
                    probability="High",
                    impact="Medium",
                    due_date=date(2027, 5, 15),
                ),
            ]
        }
    )

    # Direct helper check: drift and wrong-risk reuse
    facts = extract_deck_numeric_facts(baseline)
    assert validate_risk_target_dates([("RSK-101", "2027-04-01"), ("RSK-102", "2027-05-15")], facts) == []
    reuse_errors = validate_risk_target_dates([("RSK-101", "2027-05-15")], facts)
    assert len(reuse_errors) == 1 and "RSK-102" in reuse_errors[0]
    drift_errors = validate_risk_target_dates([("RSK-101", "2027-04-99")], facts)
    assert len(drift_errors) == 1 and "drift" in drift_errors[0]

    # End-to-end PPTX tampering check
    res = export_client_deck(baseline, tmp_path / "client_dates")
    assert check_client_deck_traceability(baseline, res.file_path) == []

    tampered_path = tmp_path / "client_dates_tampered.pptx"
    prs = pptx.Presentation(str(res.file_path))
    s12_idx = 11 + max(0, len(prs.slides) - 16)
    tbl = next(s for s in prs.slides[s12_idx].shapes if s.has_table).table
    tbl.rows[1].cells[3].text = "2027-05-15"  # wrong risk's date
    prs.save(str(tampered_path))

    findings = check_client_deck_traceability(
        baseline,
        tampered_path,
        manifest_path=res.manifest_path,
    )
    assert any(f.invariant_id == "DCK-04" and "RSK-102" in f.message for f in findings)


def test_client_deck_slide15_due_source_tagging_and_extracted_preference():
    """DCK-04: Slide 15 prefers required_validation_date ('extracted') and tags synthetic/tbd sources."""
    baseline = load_baseline("arc_genomics")
    baseline = baseline.model_copy(
        update={
            "sow_interpretation": baseline.sow_interpretation.model_copy(
                update={
                    "customer_obligations": ["Confirm stakeholder sign-off list"],
                    "ambiguity_notes": [],
                }
            ),
            "dependencies_assumptions": [
                DependencyAssumptionItem(
                    id="DEP-50",
                    type="Dependency",
                    description="Client provides production AWS account credentials.",
                    status="Open",
                    required_validation_date=date(2027, 2, 20),
                ),
            ],
        }
    )

    s15 = build_slide15_model(baseline)
    extracted_items = [it for it in s15.next_steps if it.due_source == "extracted"]
    tbd_items = [it for it in s15.next_steps if it.due_source == "tbd"]
    assert any(it.due == "2027-02-20" for it in extracted_items)
    assert any("AWS account credentials" in it.action and it.due == "2027-02-20" for it in extracted_items)
    assert any("Confirm stakeholder sign-off list" in it.action and it.due == "TBD" for it in tbd_items)
    assert all("sprint" not in it.due.lower() for it in s15.next_steps)

    # Programmatic engagements still allow synthetic_default sprint-cadence fallback when unstated
    prog_s15 = build_slide15_model(baseline.model_copy(update={"contract_type": "Programmatic"}))
    prog_synthetic = [it for it in prog_s15.next_steps if it.due_source == "synthetic_default"]
    assert any("Confirm stakeholder sign-off list" in it.action for it in prog_synthetic)

    # Empty candidates -> explicit TBD fallback with due_source='tbd'
    empty_baseline = baseline.model_copy(
        update={
            "sow_interpretation": baseline.sow_interpretation.model_copy(
                update={"customer_obligations": [], "ambiguity_notes": []}
            ),
            "dependencies_assumptions": [],
            "charter": baseline.charter.model_copy(
                update={"delivery_manager": "DM", "talent_pm": "TPM", "pmo_lead": "PMO"}
            ),
        }
    )
    s15_empty = build_slide15_model(empty_baseline)
    assert len(s15_empty.next_steps) == 1
    assert s15_empty.next_steps[0].due == "TBD"
    assert s15_empty.next_steps[0].due_source == "tbd"


def test_programmatic_slide8_cadence_derived_and_validated(tmp_path: Path):
    """DCK-04: Slide 8 derives header from sprint_cadence_weeks and validator flags contradiction."""
    baseline = load_baseline("arc_genomics").model_copy(
        update={
            "contract_type": "Programmatic",
            "charter": load_baseline("arc_genomics").charter.model_copy(
                update={"solution_overview": "Team delivers value in three-week sprints."}
            ),
        }
    )
    model = build_client_deck_model(baseline)
    assert model.sprint_cadence_weeks == 3
    assert format_sprint_cadence_title(3) == "Mobilize, deliver in three-week sprints, then close"

    res = export_client_deck(baseline, tmp_path / "prog_3wk")
    assert check_client_deck_traceability(baseline, res.file_path) == []

    # Tamper Slide 8 back to hardcoded "two-week sprints" — validator must catch contradiction
    prs = pptx.Presentation(str(res.file_path))
    s8_idx = 7 + max(0, len(prs.slides) - 16)
    for sh in prs.slides[s8_idx].shapes:
        if sh.has_text_frame and "three-week sprints" in sh.text_frame.text.lower():
            sh.text_frame.text = "Mobilize, deliver in two-week sprints, then close"
    bad_path = tmp_path / "prog_bad_cadence.pptx"
    prs.save(str(bad_path))

    findings = check_client_deck_traceability(
        baseline,
        bad_path,
        manifest_path=res.manifest_path,
    )
    assert any("three-week sprints" in f.message.lower() for f in findings)


def test_critique_condensed_text_catches_in_prose_category_mismatch():
    """DCK-04: critique_condensed_text catches 30-day warranty figure used in a 5-day acceptance sentence."""
    facts = DeckNumericFacts(
        milestone_acceptance_period_days={5},
        operational_warranty_days={30},
    )
    source = (
        "Platform delivery includes a 5-business-day acceptance review window and "
        "a 30-day operational warranty after go-live."
    )
    bad_candidate = "Client has 30 business days to review and accept each milestone deliverable."
    findings = critique_condensed_text(
        source,
        bad_candidate,
        field_name="solution_overview",
        max_chars=300,
        numeric_facts=facts,
    )
    assert any(
        f.check_id == "DCK-04"
        and f.category == "numeric_category_mismatch"
        and "milestone_acceptance_period" in f.message
        and "30" in f.message
        for f in findings
    )

    good_candidate = (
        "Client has 5 business days to review each milestone, backed by 30-day warranty support."
    )
    # Note: 30-day warranty is in a separate sentence or classified cleanly:
    good_two_sentences = (
        "Client has 5 business days to review each milestone. "
        "Go-live includes 30-day operational warranty support."
    )
    ok_findings = critique_condensed_text(
        source,
        good_two_sentences,
        field_name="solution_overview",
        max_chars=300,
        numeric_facts=facts,
    )
    assert not any(f.check_id == "DCK-04" for f in ok_findings)
