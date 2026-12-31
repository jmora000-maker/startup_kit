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
