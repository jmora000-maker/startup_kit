"""RES-05 tests for structured targeting metadata on ValidationFinding."""

from datetime import date

from src.core.models import (
    ContractAmbiguityItem,
    DecisionItem,
    Deliverable,
    Milestone,
    SOWWorkItem,
    StartupKitBaseline,
)
from src.llm.validation import validate_and_repair_baseline


def test_inv_20_phase_warning_populates_metadata():
    """INV-20 missing phase reports the exact sow_stories_catalogue[idx].phase target."""
    baseline = StartupKitBaseline(
        project_name="INV-20 Phase Metadata Test",
        deliverables=[Deliverable(id="DEL-01", name="Core Platform")],
        sow_stories_catalogue=[
            SOWWorkItem(reference="HS-201", title="Identity Setup", phase="P1", deliverable_id="DEL-01"),
            SOWWorkItem(reference="HS-202", title="Audit Pipeline", phase="", deliverable_id="DEL-01"),
        ],
    )

    report = validate_and_repair_baseline(baseline)
    phase_warnings = [
        f for f in report.findings
        if f.invariant_id == "INV-20" and "phase grouping" in f.message
    ]

    assert len(phase_warnings) == 1
    finding = phase_warnings[0]
    assert finding.field_path == "sow_stories_catalogue[1].phase"
    assert finding.domain == "backlog"
    assert finding.item_id == "HS-202"
    assert finding.expected == "non-empty phase code"
    assert finding.found == ""


def test_inv_20_title_warning_maps_back_to_catalogue_index():
    """INV-20 short/missing title resolves the true catalogue index even across deliverables."""
    baseline = StartupKitBaseline(
        project_name="INV-20 Title Metadata Test",
        deliverables=[
            Deliverable(id="DEL-01", name="Frontend Shell"),
            Deliverable(id="DEL-02", name="Backend API"),
        ],
        sow_stories_catalogue=[
            # Index 0 belongs to DEL-02 (visited second)
            SOWWorkItem(reference="HS-301", title="GraphQL Gateway Service", phase="P1", deliverable_id="DEL-02"),
            # Index 1 belongs to DEL-01 (visited first) and has a non-descriptive title
            SOWWorkItem(reference="HS-302", title="UI", phase="P1", deliverable_id="DEL-01"),
        ],
    )

    report = validate_and_repair_baseline(baseline)
    title_warnings = [
        f for f in report.findings
        if f.invariant_id == "INV-20" and "no descriptive title" in f.message
    ]

    assert len(title_warnings) == 1
    finding = title_warnings[0]
    assert finding.field_path == "sow_stories_catalogue[1].title"
    assert finding.domain == "backlog"
    assert finding.item_id == "HS-302"
    assert finding.expected == "descriptive title (>3 chars)"
    assert finding.found == "UI"


def test_inv_18_award_date_warning_populates_metadata_absent_and_unprovenanced():
    """INV-18 populates sow_awarded_date metadata for both absent and unprovenanced dates."""
    absent = StartupKitBaseline(project_name="Absent Award Date", sow_awarded_date=None)
    absent_report = validate_and_repair_baseline(absent)
    absent_findings = [f for f in absent_report.findings if f.invariant_id == "INV-18"]
    assert len(absent_findings) == 1
    assert absent_findings[0].field_path == "sow_awarded_date"
    assert absent_findings[0].domain == "charter"
    assert absent_findings[0].item_id is None
    assert absent_findings[0].expected == "stated SOW award date"
    assert absent_findings[0].found is None

    unprovenanced = StartupKitBaseline(
        project_name="Unprovenanced Award Date",
        sow_awarded_date=date(2026, 10, 7),
        award_date_source=None,
    )
    unprov_report = validate_and_repair_baseline(unprovenanced)
    unprov_findings = [f for f in unprov_report.findings if f.invariant_id == "INV-18"]
    assert len(unprov_findings) == 1
    assert unprov_findings[0].field_path == "sow_awarded_date"
    assert unprov_findings[0].domain == "charter"
    assert unprov_findings[0].item_id is None
    assert unprov_findings[0].expected == "stated SOW award date"
    assert unprov_findings[0].found == "2026-10-07 (award_date_source=None)"


def test_inv_23_missing_citation_populates_metadata():
    """INV-23 reports the exact contract_ambiguities[idx].conflicting_clauses target and raw text."""
    baseline = StartupKitBaseline(
        project_name="INV-23 Metadata Test",
        contract_ambiguities=[
            ContractAmbiguityItem(
                anomaly_id="AMB-01",
                conflicting_clauses="Section 3.1 conflicts with Section 4.2 on review turnaround.",
            ),
            ContractAmbiguityItem(
                anomaly_id="AMB-02",
                conflicting_clauses="Delivery timeline is described as both flexible and fixed.",
            ),
        ],
    )

    report = validate_and_repair_baseline(baseline)
    inv_23 = [f for f in report.findings if f.invariant_id == "INV-23"]

    assert len(inv_23) == 1
    finding = inv_23[0]
    assert finding.field_path == "contract_ambiguities[1].conflicting_clauses"
    assert finding.domain == "conflicts"
    assert finding.item_id == "AMB-02"
    assert finding.expected == "clause or document citation"
    assert finding.found == "Delivery timeline is described as both flexible and fixed."
    assert baseline.contract_ambiguities[1].conflicting_clauses.startswith("[CITATION MISSING] ")


def test_non_mappable_findings_leave_targeting_fields_none():
    """INV-01, INV-07, INV-38, and INV-39 remain untouched with field_path=None."""
    baseline = StartupKitBaseline(
        project_name="Non-mappable Findings Test",
        deliverables=[Deliverable(id="DEL-01", name="Core API")],
        milestones=[
            Milestone(id="M1", description="P1 Foundation accepted"),
            Milestone(id="M2", description="P1 Integration testing completed"),
        ],
        decisions=[
            DecisionItem(id="DEC-01", decision_text="Project delivers four sequential acceptance gates."),
        ],
        sow_stories_catalogue=[
            SOWWorkItem(reference="WO-01", reference_kind="Deliverable number", title="Auth API", phase="P1", deliverable_id="DEL-01"),
            SOWWorkItem(reference="WO-02", reference_kind="Deliverable number", title="Billing API", phase="P1", deliverable_id="DEL-01"),
        ],
    )

    report = validate_and_repair_baseline(
        baseline,
        date_conflict_warning="Disagreeing award dates: 2026-10-07 vs 2026-10-14",
    )

    by_id = {}
    for f in report.findings:
        by_id.setdefault(f.invariant_id, []).append(f)

    assert len(by_id["INV-01"]) == 2  # warning + repaired
    assert len(by_id["INV-07"]) == 1  # repaired
    assert len(by_id["INV-38"]) == 1  # warning
    assert len(by_id["INV-39"]) == 1  # warning

    for inv_id in ("INV-01", "INV-07", "INV-38", "INV-39"):
        for f in by_id[inv_id]:
            assert f.field_path is None
            assert f.domain is None
            assert f.item_id is None
            assert f.expected is None
            assert f.found is None
