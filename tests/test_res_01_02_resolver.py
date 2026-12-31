"""RES-01/RES-02 unit tests for Resolver retry loop and StartupKitController hook wiring."""

from datetime import date
from pathlib import Path
from typing import Any, List, Optional, Type

import pytest

from src.agentic.resolver import (
    _FieldPatch,
    _apply_allowlisted_patch,
    _assert_only_allowed_paths_changed,
    resolve_extraction_findings,
)
from src.config import config
from src.core.interfaces import ILLMClient
from src.core.models import (
    ContractAmbiguityItem,
    ExtractedDocument,
    OutputSelection,
    StartupKitBaseline,
    ValidationFinding,
    ValidationReport,
)
from src.extractors.service import IngestionService
from src.generators.docx_generator import DocxGenerator
from src.llm.aggregator import BaselineAggregator
from src.llm.mock_responses import create_mock_llm_client
from src.llm.validation import validate_and_repair_baseline
from src.orchestrator import StartupKitController
from src.review_storage.local import LocalReviewStorage


class _SequencePatchLLM(ILLMClient):
    """Minimal ILLMClient returning a scripted sequence of _FieldPatch responses."""

    def __init__(self, responses: List[Any]):
        self._responses = list(responses)
        self.calls: List[str] = []

    def generate_structured(
        self,
        prompt: str,
        schema: Type[Any],
        system_prompt: Optional[str] = None,
    ) -> Any:
        self.calls.append(prompt)
        if not self._responses:
            raise AssertionError("Unexpected extra LLM call in test")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def generate_text(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
    ) -> str:
        raise NotImplementedError


def _sample_docs() -> List[ExtractedDocument]:
    return [
        ExtractedDocument(
            file_path=Path("Syngenta_SOW.docx"),
            file_name="Syngenta_SOW.docx",
            file_type="docx",
            text_content="Section 4.2 states payment milestones are net 30 upon acceptance.",
            metadata={"document_role": "sow"},
        )
    ]


def _baseline_with_inv23_ambiguity() -> StartupKitBaseline:
    return StartupKitBaseline(
        project_name="Resolver Test Project",
        sow_awarded_date=date(2026, 10, 1),
        award_date_source="stated",
        governance_tier="Partnered",
        contract_ambiguities=[
            ContractAmbiguityItem(
                anomaly_id="AMB-01",
                conflicting_clauses="Payment terms conflict between drafts.",
            )
        ],
    )


def test_config_max_extraction_retries_defaults_to_two():
    assert config.max_extraction_retries == 2


def test_resolver_clears_finding_on_first_attempt_without_unrelated_drift():
    baseline = _baseline_with_inv23_ambiguity()
    initial_report = validate_and_repair_baseline(baseline)

    target_findings = [f for f in initial_report.findings if f.invariant_id == "INV-23"]
    assert len(target_findings) == 1
    assert target_findings[0].field_path == "contract_ambiguities[0].conflicting_clauses"

    llm = _SequencePatchLLM(
        [
            _FieldPatch(
                field_path="contract_ambiguities[0].conflicting_clauses",
                value="Section 4.2 specifies net 30 payment terms.",
            )
        ]
    )

    resolved_baseline, resolved_report, escalation_notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=initial_report,
        documents=_sample_docs(),
        llm_client=llm,
        max_retries=2,
    )

    assert len(llm.calls) == 1
    assert "AMB-01" in llm.calls[0]
    assert "contract_ambiguities[0].conflicting_clauses" in llm.calls[0]
    assert resolved_baseline.contract_ambiguities[0].conflicting_clauses == (
        "Section 4.2 specifies net 30 payment terms."
    )
    # Unrelated fields remain untouched.
    assert resolved_baseline.project_name == "Resolver Test Project"
    assert resolved_baseline.governance_tier == "Partnered"
    assert resolved_baseline.sow_awarded_date == date(2026, 10, 1)
    assert not any(f.invariant_id == "INV-23" for f in resolved_report.findings)
    assert escalation_notes is None


def test_resolver_clears_finding_on_last_allowed_attempt():
    baseline = _baseline_with_inv23_ambiguity()
    initial_report = validate_and_repair_baseline(baseline)

    llm = _SequencePatchLLM(
        [
            # Attempt 1: still missing any citation -> fails re-validation
            _FieldPatch(
                field_path="contract_ambiguities[0].conflicting_clauses",
                value="Still vague wording with no citation.",
            ),
            # Attempt 2 (last allowed): includes Section 4.2 -> clears INV-23
            _FieldPatch(
                field_path="contract_ambiguities[0].conflicting_clauses",
                value="Section 4.2 clarifies net 30 payment timing.",
            ),
        ]
    )

    resolved_baseline, resolved_report, escalation_notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=initial_report,
        documents=_sample_docs(),
        llm_client=llm,
        max_retries=2,
    )

    assert len(llm.calls) == 2
    assert resolved_baseline.contract_ambiguities[0].conflicting_clauses == (
        "Section 4.2 clarifies net 30 payment timing."
    )
    assert not any(f.invariant_id == "INV-23" for f in resolved_report.findings)
    assert escalation_notes is None


def test_resolver_exhausts_retries_leaves_field_and_emits_escalation_notes():
    baseline = _baseline_with_inv23_ambiguity()
    initial_report = validate_and_repair_baseline(baseline)
    original_clause = baseline.contract_ambiguities[0].conflicting_clauses

    llm = _SequencePatchLLM(
        [
            _FieldPatch(
                field_path="contract_ambiguities[0].conflicting_clauses",
                value="Still no citation on attempt 1.",
            ),
            _FieldPatch(
                field_path="contract_ambiguities[0].conflicting_clauses",
                value="Still no citation on attempt 2.",
            ),
        ]
    )

    resolved_baseline, resolved_report, escalation_notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=initial_report,
        documents=_sample_docs(),
        llm_client=llm,
        max_retries=2,
    )

    assert len(llm.calls) == 2
    # Original field value is preserved when retries are exhausted.
    assert resolved_baseline.contract_ambiguities[0].conflicting_clauses == original_clause
    assert any(f.invariant_id == "INV-23" for f in resolved_report.findings)
    assert escalation_notes is not None
    assert len(escalation_notes) == 1
    assert "INV-23" in escalation_notes[0]
    assert "contract_ambiguities[0].conflicting_clauses" in escalation_notes[0]
    assert "2 extraction retries" in escalation_notes[0]


def test_resolver_skips_llm_for_non_single_field_findings_and_escalates():
    baseline = StartupKitBaseline(
        project_name="Clean Single Fields",
        sow_awarded_date=date(2026, 10, 1),
        award_date_source="stated",
    )
    report = ValidationReport(
        findings=[
            ValidationFinding(
                invariant_id="INV-39",
                severity="warning",
                message="Deliverable count (1) does not match SOW Work Output item count (2).",
                field_path=None,
                domain="deliverables",
                expected="2",
                found="1",
            )
        ]
    )
    llm = _SequencePatchLLM([])

    resolved_baseline, resolved_report, escalation_notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=report,
        documents=_sample_docs(),
        llm_client=llm,
        max_retries=2,
    )

    assert llm.calls == []
    assert resolved_baseline is baseline
    assert resolved_report is report
    assert escalation_notes is not None
    assert len(escalation_notes) == 1
    assert "INV-39" in escalation_notes[0]
    assert "escalated without retry" in escalation_notes[0]


def test_allowlist_guard_blocks_non_allowlisted_field_mutation():
    baseline = _baseline_with_inv23_ambiguity()
    drifted = baseline.model_copy(deep=True)
    drifted.governance_tier = "Elevated"

    with pytest.raises(AssertionError, match="non-allowlisted"):
        _assert_only_allowed_paths_changed(
            baseline,
            drifted,
            allowed_paths={"contract_ambiguities[0].conflicting_clauses"},
        )

    with pytest.raises(AssertionError, match="non-allowlisted"):
        _apply_allowlisted_patch(
            baseline,
            "governance_tier",
            "Elevated",
            allowed_paths={"contract_ambiguities[0].conflicting_clauses"},
        )


def test_controller_run_invokes_retry_hook_before_date_shift_and_threads_escalation_notes(
    populated_inputs_dir,
    tmp_path,
    monkeypatch,
):
    storage_dir = tmp_path / "review_queue"
    storage = LocalReviewStorage(base_dir=storage_dir)
    monkeypatch.setattr("src.review_storage.get_review_storage", lambda: storage)

    mock_llm = create_mock_llm_client()
    controller = StartupKitController(
        ingestion_service=IngestionService(),
        llm_client=mock_llm,
        aggregator=BaselineAggregator(),
        doc_writer=DocxGenerator(),
    )

    hook_calls = []
    shift_called_at = []
    real_shift = __import__("src.core.dates", fromlist=["shift_baseline_dates"]).shift_baseline_dates

    def _tracked_shift(baseline, target_date):
        shift_called_at.append(len(hook_calls))
        return real_shift(baseline, target_date)

    monkeypatch.setattr("src.core.dates.shift_baseline_dates", _tracked_shift)

    expected_notes = ["INV-18 (sow_awarded_date): still unresolved after 2 extraction retries."]

    def _fake_retry_hook(baseline, validation_report, documents, llm_client, date_warning):
        hook_calls.append(
            {
                "baseline": baseline,
                "validation_report": validation_report,
                "documents": documents,
                "llm_client": llm_client,
                "date_warning": date_warning,
            }
        )
        updated = baseline.model_copy(deep=True)
        updated.project_name = "Hook-Updated Project Name"
        return updated, validation_report, expected_notes

    result = controller.run(
        inputs_dir=populated_inputs_dir,
        output_dir=tmp_path / "output",
        outputs=OutputSelection(kit=True, checklist=False, workbook=False, slides=False),
        start_date=date(2027, 1, 4),
        pause_for_review=True,
        retry_hook=_fake_retry_hook,
    )

    assert len(hook_calls) == 1
    call = hook_calls[0]
    assert isinstance(call["baseline"], StartupKitBaseline)
    assert isinstance(call["validation_report"], ValidationReport)
    assert len(call["documents"]) > 0
    assert call["llm_client"] is mock_llm
    # Hook must run BEFORE shift_baseline_dates
    assert shift_called_at == [1]

    assert result.paused is True
    assert result.run_id is not None
    stored_run = storage.get_run(result.run_id)
    assert stored_run.escalation_notes is not None
    for note in expected_notes:
        assert note in stored_run.escalation_notes
    assert stored_run.baseline["project_name"] == "Hook-Updated Project Name"


def test_res08_run_generate_wires_resolver_automatically_with_live_client(
    tmp_path,
    monkeypatch,
):
    """End-to-end: _run_generate wires build_resolver_retry_hook automatically (no explicit retry_hook)."""
    from src.review_ui import generate as gen_module

    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    monkeypatch.setattr("src.review_storage.get_review_storage", lambda: storage)

    built_clients: List[ILLMClient] = []
    mock_llm = create_mock_llm_client()
    patch_calls: List[str] = []
    orig_generate_structured = mock_llm.generate_structured

    def _tracking_generate_structured(prompt: str, schema: Type[Any], system_prompt: Optional[str] = None):
        if schema is _FieldPatch:
            patch_calls.append(prompt)
            return _FieldPatch(field_path="sow_awarded_date", value=None)
        return orig_generate_structured(prompt=prompt, schema=schema, system_prompt=system_prompt)

    mock_llm.generate_structured = _tracking_generate_structured

    def _fake_build_app_llm_client(**kwargs):
        built_clients.append(mock_llm)
        return mock_llm

    monkeypatch.setattr(gen_module, "build_app_llm_client", _fake_build_app_llm_client)

    class _FakeUpload:
        def __init__(self, name: str, data: bytes):
            self.name = name
            self._data = data

        def getvalue(self) -> bytes:
            return self._data

    sow_bytes = (
        b"Statement of Work for RES-08 Test Engagement. "
        b"The fixed fee for all project deliverables is $19,650.00 upon formal acceptance. "
        b"All work shall be performed according to the agreed project charter and schedule."
    )
    result = gen_module._run_generate(
        uploaded_sow_files=[_FakeUpload("RES08_SOW.txt", sow_bytes)],
        mock=True,
        outputs=OutputSelection(kit=False, checklist=False, workbook=False, slides=False),
        pause_for_review=True,
    )

    assert len(built_clients) == 1
    assert result.paused is True
    assert result.run_id is not None
    # Resolver executed automatically through the live llm_client built by _run_generate.
    assert len(patch_calls) >= config.max_extraction_retries
    stored_run = storage.get_run(result.run_id)
    assert stored_run.escalation_notes is not None
    assert any(
        f"still unresolved after {config.max_extraction_retries} extraction" in note
        for note in stored_run.escalation_notes
    )


def test_res08_cli_mode1_wires_resolver_automatically_with_live_client(
    tmp_path,
    monkeypatch,
):
    """End-to-end: CLI Mode 1 (main.py) wires build_resolver_retry_hook automatically."""
    import sys

    import main as main_module

    inputs_dir = tmp_path / "inputs"
    inputs_dir.mkdir()
    (inputs_dir / "RES08_SOW.txt").write_text(
        "Statement of Work for RES-08 CLI Test Engagement. "
        "The fixed fee for all project deliverables is $19,650.00 upon formal acceptance. "
        "All work shall be performed according to the agreed project charter and schedule.",
        encoding="utf-8",
    )
    output_dir = tmp_path / "output"

    built_clients: List[ILLMClient] = []
    mock_llm = create_mock_llm_client()
    patch_calls: List[str] = []
    orig_generate_structured = mock_llm.generate_structured

    def _tracking_generate_structured(prompt: str, schema: Type[Any], system_prompt: Optional[str] = None):
        if schema is _FieldPatch:
            patch_calls.append(prompt)
            return _FieldPatch(field_path="sow_awarded_date", value=None)
        return orig_generate_structured(prompt=prompt, schema=schema, system_prompt=system_prompt)

    mock_llm.generate_structured = _tracking_generate_structured

    def _fake_build_llm_client(**kwargs):
        built_clients.append(mock_llm)
        return mock_llm

    monkeypatch.setattr(main_module, "build_llm_client", _fake_build_llm_client)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main.py",
            "--inputs-dir",
            str(inputs_dir),
            "--output-dir",
            str(output_dir),
            "--mock",
            "--non-interactive",
            "--kit",
        ],
    )

    exit_code = main_module.main()

    assert exit_code == 0
    assert len(built_clients) == 1
    # Resolver executed automatically through the live llm_client built by main.py.
    assert len(patch_calls) >= config.max_extraction_retries


def test_res08_resolver_rejects_patch_introducing_ungrounded_fidelity_finding():
    """Fix 2: Resolver rejects a patch that introduces a new ungrounded BAS-12 finding."""
    from src.core.models import CommercialGuardrail
    from src.llm.fidelity_audit import audit_extraction_fidelity

    docs = [
        ExtractedDocument(
            file_path=Path("SOW.docx"),
            file_name="SOW.docx",
            file_type="docx",
            text_content=(
                "Statement of Work Section 3 Compensation. Award date: October 1, 2026. "
                "The total fixed fee budget for this engagement is $19,650.00 payable upon milestone acceptance. "
                "All invoices are due net 30 from receipt of approved invoice."
            ),
            metadata={"document_role": "sow"},
        ),
        ExtractedDocument(
            file_path=Path("Deck.docx"),
            file_name="Deck.docx",
            file_type="docx",
            text_content=(
                "Executive Kickoff Presentation Slide 4 Budget Summary. "
                "Estimated total project budget is $25,000 across the delivery period."
            ),
            metadata={"document_role": "supporting"},
        ),
    ]
    baseline = StartupKitBaseline(
        project_name="Fidelity Reject Test",
        contract_type="Fixed Bid",
        sow_awarded_date=date(2026, 10, 1),
        award_date_source="stated",
        governance_tier="Partnered",
        commercial_guardrails=CommercialGuardrail(
            budget_baseline="Total project budget is $25,000.",
            escalation_threshold="Escalate if schedule variance exceeds agreed milestone baseline.",
        ),
    )
    report = validate_and_repair_baseline(baseline)
    fidelity_findings = audit_extraction_fidelity(baseline, docs)
    assert any(
        f.field_path == "commercial_guardrails.budget_baseline" and f.severity == "error"
        for f in fidelity_findings
    )
    report.findings.extend(fidelity_findings)

    # First attempt introduces an ungrounded "$99,999.00" (must be rejected even though
    # ungrounded rank 2 < supporting_conflicts_sow rank 3); second attempt repeats "$99,999.00".
    llm = _SequencePatchLLM(
        [
            _FieldPatch(
                field_path="commercial_guardrails.budget_baseline",
                value="Total project budget is $99,999.00.",
            ),
            _FieldPatch(
                field_path="commercial_guardrails.budget_baseline",
                value="Total project budget is $99,999.00.",
            ),
        ]
    )

    resolved_baseline, resolved_report, escalation_notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=report,
        documents=docs,
        llm_client=llm,
        max_retries=2,
    )

    assert len(llm.calls) == 2
    assert resolved_baseline.commercial_guardrails.budget_baseline == "Total project budget is $25,000."
    assert any(
        f.invariant_id == "BAS-12"
        and f.field_path == "commercial_guardrails.budget_baseline"
        and f.severity == "error"
        for f in resolved_report.findings
    )
    assert escalation_notes is not None
    assert any(
        "BAS-12 (commercial_guardrails.budget_baseline)" in note
        and "still unresolved after 2 extraction retries" in note
        for note in escalation_notes
    )


def test_res08_resolver_rejects_clean_field_regression_and_preserves_other_bas12_findings():
    """Fix 2: Unrelated BAS-12 findings don't block a good patch, while a new conflict on target rejects it."""
    from src.core.models import CommercialGuardrail
    from src.llm.fidelity_audit import audit_extraction_fidelity

    docs = [
        ExtractedDocument(
            file_path=Path("SOW.docx"),
            file_name="SOW.docx",
            file_type="docx",
            text_content=(
                "Statement of Work Section 3 Compensation. Award date: October 1, 2026. "
                "The total fixed fee budget for this engagement is $19,650.00 payable upon milestone acceptance. "
                "Prepayment requirement is 50% upon signing. "
                "All invoices are due net 30 from receipt of approved invoice."
            ),
            metadata={"document_role": "sow"},
        ),
        ExtractedDocument(
            file_path=Path("Deck.docx"),
            file_name="Deck.docx",
            file_type="docx",
            text_content=(
                "Executive Kickoff Presentation Slide 4 Budget Summary. "
                "Estimated total project budget is $25,000 across the delivery period. "
                "Escalation threshold is 80% of budget consumed."
            ),
            metadata={"document_role": "supporting"},
        ),
    ]
    baseline = StartupKitBaseline(
        project_name="Fidelity Scope Test",
        contract_type="Time and Materials",
        sow_awarded_date=date(2026, 10, 1),
        award_date_source="stated",
        governance_tier="Partnered",
        commercial_guardrails=CommercialGuardrail(
            budget_baseline="Total project budget is $25,000.",
            escalation_threshold="Escalate if variance exceeds agreed threshold.",
        ),
    )
    report = validate_and_repair_baseline(baseline)
    report.findings.extend(audit_extraction_fidelity(baseline, docs))
    # Add a synthetic retryable warning on escalation_threshold (currently clean on BAS-12).
    report.findings.append(
        ValidationFinding(
            invariant_id="TEST-01",
            severity="warning",
            field_path="commercial_guardrails.escalation_threshold",
            message="Trigger retry on clean field.",
        )
    )

    llm = _SequencePatchLLM(
        [
            # Exhaust budget_baseline retries with unchanged conflicting value
            _FieldPatch(
                field_path="commercial_guardrails.budget_baseline",
                value="Total project budget is $25,000.",
            ),
            _FieldPatch(
                field_path="commercial_guardrails.budget_baseline",
                value="Total project budget is $25,000.",
            ),
            # On escalation_threshold, introduce a supporting-doc conflict (80% vs SOW 50%) -> rejected!
            _FieldPatch(
                field_path="commercial_guardrails.escalation_threshold",
                value="Escalate at 80% of budget consumed.",
            ),
            # Second attempt uses SOW-grounded value (50%) -> accepted even though budget_baseline still has BAS-12 error!
            _FieldPatch(
                field_path="commercial_guardrails.escalation_threshold",
                value="Escalate at 50% prepayment milestone review.",
            ),
        ]
    )

    resolved_baseline, resolved_report, escalation_notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=report,
        documents=docs,
        llm_client=llm,
        max_retries=2,
    )

    assert len(llm.calls) == 4
    assert resolved_baseline.commercial_guardrails.budget_baseline == "Total project budget is $25,000."
    assert (
        resolved_baseline.commercial_guardrails.escalation_threshold
        == "Escalate at 50% prepayment milestone review."
    )
    # Unrelated BAS-12 error on budget_baseline is preserved.
    assert any(
        f.invariant_id == "BAS-12"
        and f.field_path == "commercial_guardrails.budget_baseline"
        and f.severity == "error"
        for f in resolved_report.findings
    )
    # TEST-01 on escalation_threshold cleared cleanly.
    assert not any(f.invariant_id == "TEST-01" for f in resolved_report.findings)
    assert escalation_notes is not None
    assert any("BAS-12 (commercial_guardrails.budget_baseline)" in note for note in escalation_notes)


def test_res09_raid_items_due_date_retry_and_warning_logs(caplog):
    """RES-09: array-index raid_items[7].due_date is retry-eligible and emits WARNING lifecycle logs."""
    import logging

    from src.core.models import RiskAssumption
    from src.llm.fidelity_audit import audit_extraction_fidelity

    docs = [
        ExtractedDocument(
            file_path=Path("SOW.docx"),
            file_name="SOW.docx",
            file_type="docx",
            text_content=(
                "Statement of Work for Product Discovery Phase. "
                "The engagement begins on October 1, 2026 and runs through December 15, 2026. "
                "All final discovery deliverables are due on December 15, 2026 upon formal review."
            ),
            metadata={"document_role": "sow"},
        ),
    ]
    raid_items = [
        RiskAssumption(id=f"R-{i + 1}", description=f"Risk item {i + 1}")
        for i in range(7)
    ]
    raid_items.append(
        RiskAssumption(id="R-8", description="Final discovery risk", due_date=date(2027, 2, 22))
    )
    baseline = StartupKitBaseline(
        project_name="InnFACT RES-09 Test",
        contract_type="Time and Materials",
        sow_awarded_date=date(2026, 10, 1),
        award_date_source="stated",
        governance_tier="Partnered",
        raid_items=raid_items,
    )
    report = validate_and_repair_baseline(baseline)
    fidelity_findings = audit_extraction_fidelity(baseline, docs)
    assert any(
        f.invariant_id == "BAS-12"
        and f.field_path == "raid_items[7].due_date"
        and f.severity == "warning"
        for f in fidelity_findings
    )
    report.findings.extend(fidelity_findings)

    llm = _SequencePatchLLM(
        [
            # Attempt 1: still returns an ungrounded date -> REJECTED
            _FieldPatch(field_path="raid_items[7].due_date", value="2027-03-01"),
            # Attempt 2: returns the grounded SOW date -> ACCEPTED
            _FieldPatch(field_path="raid_items[7].due_date", value="2026-12-15"),
        ]
    )

    with caplog.at_level(logging.WARNING, logger="src.agentic.resolver"):
        resolved_baseline, resolved_report, _ = resolve_extraction_findings(
            baseline=baseline,
            validation_report=report,
            documents=docs,
            llm_client=llm,
            max_retries=2,
        )

    assert len(llm.calls) == 2
    assert resolved_baseline.raid_items[7].due_date == date(2026, 12, 15)
    assert not any(
        f.invariant_id == "BAS-12" and f.field_path == "raid_items[7].due_date"
        for f in resolved_report.findings
    )

    messages = [rec.getMessage() for rec in caplog.records]
    assert any("Resolver selected 1 retry-eligible finding(s)" in m and "raid_items[7].due_date" in m for m in messages)
    assert any("generated _FieldPatch for BAS-12 (raid_items[7].due_date)" in m and "2027-03-01" in m for m in messages)
    assert any("rejected due to BAS-12 fidelity regression" in m for m in messages)
    assert any("ACCEPTED for BAS-12 (raid_items[7].due_date)" in m for m in messages)


def test_res10_cleared_raid_due_date_emits_info_note_and_drops_stale_warning():
    """RES-10: clearing ungrounded RAID due dates to None emits INFO (auto-cleared) notes, while unresolved findings stay escalated once."""
    from src.core.models import RiskAssumption
    from src.llm.fidelity_audit import audit_extraction_fidelity

    docs = [
        ExtractedDocument(
            file_path=Path("InnFACT_SOW.docx"),
            file_name="InnFACT_SOW.docx",
            file_type="docx",
            text_content=(
                "Statement of Work for InnFACT Product Discovery Phase. "
                "The engagement begins on October 1, 2026 and runs through December 15, 2026. "
                "All final discovery deliverables are due on December 15, 2026 upon formal review."
            ),
            metadata={"document_role": "sow"},
        ),
    ]
    raid_items = [
        RiskAssumption(id=f"R-{i + 1}", description=f"Risk item {i + 1}")
        for i in range(8)
    ]
    raid_items[5].due_date = date(2027, 1, 15)
    raid_items[6].due_date = date(2027, 2, 10)
    raid_items[7].due_date = date(2027, 2, 22)

    baseline = StartupKitBaseline(
        project_name="InnFACT Product Discovery Phase",
        contract_type="Time and Materials",
        sow_awarded_date=date(2026, 10, 1),
        award_date_source="stated",
        governance_tier="Partnered",
        raid_items=raid_items,
    )
    report = validate_and_repair_baseline(baseline)
    fidelity_findings = audit_extraction_fidelity(baseline, docs)
    report.findings.extend(fidelity_findings)

    llm = _SequencePatchLLM(
        [
            # raid_items[5].due_date cleared to None
            _FieldPatch(field_path="raid_items[5].due_date", value=None),
            # raid_items[6].due_date stays ungrounded for both retries
            _FieldPatch(field_path="raid_items[6].due_date", value="2027-03-01"),
            _FieldPatch(field_path="raid_items[6].due_date", value="2027-03-02"),
            # raid_items[7].due_date cleared to None
            _FieldPatch(field_path="raid_items[7].due_date", value=None),
        ]
    )

    resolved_baseline, resolved_report, escalation_notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=report,
        documents=docs,
        llm_client=llm,
        max_retries=2,
    )

    assert resolved_baseline.raid_items[5].due_date is None
    assert resolved_baseline.raid_items[7].due_date is None
    assert resolved_baseline.raid_items[6].due_date == date(2027, 2, 10)

    remaining_paths = {
        f.field_path
        for f in resolved_report.findings
        if f.invariant_id == "BAS-12" and f.severity in ("error", "warning")
    }
    assert remaining_paths == {"raid_items[6].due_date"}

    assert escalation_notes is not None
    # Cleared RAID items get distinct INFO notes and no stale WARNING/unresolved notes
    assert any(
        n.startswith("INFO (auto-cleared): BAS-12 (raid_items[5].due_date)")
        and "2027-01-15" in n
        for n in escalation_notes
    )
    assert any(
        n.startswith("INFO (auto-cleared): BAS-12 (raid_items[7].due_date)")
        and "2027-02-22" in n
        for n in escalation_notes
    )
    assert not any(
        "raid_items[5].due_date" in n and ("WARNING" in n or "still unresolved" in n)
        for n in escalation_notes
    )
    assert not any(
        "raid_items[7].due_date" in n and ("WARNING" in n or "still unresolved" in n)
        for n in escalation_notes
    )
    # Unresolved item appears exactly once
    item6_notes = [n for n in escalation_notes if "raid_items[6].due_date" in n]
    assert len(item6_notes) == 1
    assert "still unresolved" in item6_notes[0]


def test_res10_raid_due_date_replaced_with_grounded_date_stays_silent():
    """RES-10: replacing an ungrounded RAID due date with a real grounded SOW date emits no INFO (auto-cleared) note."""
    from src.core.models import RiskAssumption
    from src.llm.fidelity_audit import audit_extraction_fidelity

    docs = [
        ExtractedDocument(
            file_path=Path("InnFACT_SOW.docx"),
            file_name="InnFACT_SOW.docx",
            file_type="docx",
            text_content=(
                "Statement of Work for InnFACT Product Discovery Phase. "
                "The engagement begins on October 1, 2026 and runs through December 15, 2026. "
                "All final discovery deliverables are due on December 15, 2026 upon formal review."
            ),
            metadata={"document_role": "sow"},
        ),
    ]
    raid_items = [
        RiskAssumption(id=f"R-{i + 1}", description=f"Risk item {i + 1}")
        for i in range(8)
    ]
    raid_items[7].due_date = date(2027, 2, 22)
    baseline = StartupKitBaseline(
        project_name="InnFACT Product Discovery Phase",
        contract_type="Time and Materials",
        sow_awarded_date=date(2026, 10, 1),
        award_date_source="stated",
        governance_tier="Partnered",
        raid_items=raid_items,
    )
    report = validate_and_repair_baseline(baseline)
    report.findings.extend(audit_extraction_fidelity(baseline, docs))

    llm = _SequencePatchLLM(
        [_FieldPatch(field_path="raid_items[7].due_date", value="2026-12-15")]
    )
    resolved_baseline, _, escalation_notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=report,
        documents=docs,
        llm_client=llm,
        max_retries=2,
    )

    assert resolved_baseline.raid_items[7].due_date == date(2026, 12, 15)
    assert escalation_notes is None


def test_res10_orchestrator_drops_stale_and_duplicate_bas12_notes(tmp_path, monkeypatch):
    """RES-10: orchestrator.run() with retry_hook never appends stale/duplicate pre-retry BAS-12 notes; without retry_hook it still emits them."""
    from src.agentic.resolver import build_resolver_retry_hook
    from src.core.models import RiskAssumption

    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    monkeypatch.setattr("src.review_storage.get_review_storage", lambda: storage)

    inputs_dir = tmp_path / "inputs"
    inputs_dir.mkdir()
    (inputs_dir / "InnFACT_SOW.txt").write_text(
        "Statement of Work for InnFACT Product Discovery Phase. "
        "The engagement begins on October 1, 2026 and runs through December 15, 2026. "
        "All final discovery deliverables are due on December 15, 2026 upon formal review.",
        encoding="utf-8",
    )

    def _make_baseline_with_innfact_raid(*args, **kwargs):
        raid_items = [
            RiskAssumption(id=f"R-{i + 1}", description=f"Risk item {i + 1}")
            for i in range(8)
        ]
        raid_items[5].due_date = date(2027, 1, 15)
        raid_items[6].due_date = date(2027, 2, 10)
        raid_items[7].due_date = date(2027, 2, 22)
        return StartupKitBaseline(
            project_name="InnFACT Product Discovery Phase",
            contract_type="Time and Materials",
            sow_awarded_date=date(2026, 10, 1),
            award_date_source="stated",
            governance_tier="Partnered",
            raid_items=raid_items,
        )

    mock_llm = create_mock_llm_client()
    orig_generate_structured = mock_llm.generate_structured

    def _patch_generate_structured(prompt: str, schema: Type[Any], system_prompt: Optional[str] = None):
        if schema is _FieldPatch:
            if "Field path: raid_items[5].due_date" in prompt:
                return _FieldPatch(field_path="raid_items[5].due_date", value=None)
            if "Field path: raid_items[7].due_date" in prompt:
                return _FieldPatch(field_path="raid_items[7].due_date", value=None)
            if "Field path: raid_items[6].due_date" in prompt:
                return _FieldPatch(field_path="raid_items[6].due_date", value="2027-03-01")
        return orig_generate_structured(prompt=prompt, schema=schema, system_prompt=system_prompt)

    mock_llm.generate_structured = _patch_generate_structured

    controller = StartupKitController(llm_client=mock_llm)
    monkeypatch.setattr(controller.aggregator, "aggregate", _make_baseline_with_innfact_raid)

    # Case 1: With retry_hook -> stale warnings removed, INFO notes added, unresolved note not duplicated
    result_with_hook = controller.run(
        inputs_dir=inputs_dir,
        output_dir=tmp_path / "output_hook",
        outputs=OutputSelection(kit=False, checklist=False, workbook=False, slides=False),
        pause_for_review=True,
        retry_hook=build_resolver_retry_hook(max_retries=2),
    )
    notes_with_hook = storage.get_run(result_with_hook.run_id).escalation_notes or []
    assert any(
        n.startswith("INFO (auto-cleared): BAS-12 (raid_items[5].due_date)")
        for n in notes_with_hook
    )
    assert any(
        n.startswith("INFO (auto-cleared): BAS-12 (raid_items[7].due_date)")
        for n in notes_with_hook
    )
    assert not any("WARNING (extraction fidelity):" in n for n in notes_with_hook)
    assert len([n for n in notes_with_hook if "raid_items[6].due_date" in n]) == 1

    # Case 2: Without retry_hook -> BAS-12 warnings still emitted
    result_no_hook = controller.run(
        inputs_dir=inputs_dir,
        output_dir=tmp_path / "output_no_hook",
        outputs=OutputSelection(kit=False, checklist=False, workbook=False, slides=False),
        pause_for_review=True,
        retry_hook=None,
    )
    notes_no_hook = storage.get_run(result_no_hook.run_id).escalation_notes or []
    assert any(
        "WARNING (extraction fidelity):" in n and "raid_items[5].due_date" in n
        for n in notes_no_hook
    )
    assert any(
        "WARNING (extraction fidelity):" in n and "raid_items[7].due_date" in n
        for n in notes_no_hook
    )
