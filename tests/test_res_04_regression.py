"""RES-04 deterministic regression tests comparing no-retry vs. Resolver-assisted runs."""

import copy
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Type

import pytest

from src.agentic.resolver import _FieldPatch, resolve_extraction_findings
from src.core.interfaces import ILLMClient
from src.core.models import ExtractedDocument, OutputSelection, StartupKitBaseline
from src.extractors.service import IngestionService
from src.generators.docx_generator import DocxGenerator
from src.llm.aggregator import BaselineAggregator
from src.llm.mock_responses import create_mock_llm_client
from src.llm.validation import validate_and_repair_baseline
from src.orchestrator import StartupKitController
from src.review_storage.local import LocalReviewStorage
from tests.test_invariants import FIXTURE_NAMES

FIXTURES_DIR = Path("tests/fixtures/sow")

CLEAN_FIXTURES = {
    "arc_genomics",
    "arc_overextracted",
    "arc_application_implementation",
}

# Plausible corrected values for the real INV-20 warnings in non-clean fixtures.
_SCRIPTED_PATCHES_BY_FIXTURE: Dict[str, Dict[str, str]] = {
    "mock_sow": {
        "sow_stories_catalogue[0].phase": "Phase 1",
        "sow_stories_catalogue[0].title": "Cloud Architecture & Security Design",
    },
    "no_story_ids": {
        "sow_stories_catalogue[0].phase": "Phase 3",
        "sow_stories_catalogue[0].title": "Platform Deployment Runbook and Operational Documentation",
    },
    "numbered_deliverables": {
        "sow_stories_catalogue[0].phase": "Phase 1",
        "sow_stories_catalogue[0].title": "Cloud Data Landing Zone Architecture and Terraform Configuration",
        "sow_stories_catalogue[1].phase": "Phase 1",
        "sow_stories_catalogue[1].title": "Security and Encryption Controls",
        "sow_stories_catalogue[2].phase": "Phase 2",
        "sow_stories_catalogue[2].title": "Kafka Ingestion Pipelines and Transformation Workers",
        "sow_stories_catalogue[3].phase": "Phase 2",
        "sow_stories_catalogue[3].title": "Historical Ledger Data Cleansing and Migration Scripts",
        "sow_stories_catalogue[4].phase": "Phase 3",
        "sow_stories_catalogue[4].title": "Dual-Run Automated Ledger Balance Reconciliation Tool",
        "sow_stories_catalogue[5].phase": "Phase 3",
        "sow_stories_catalogue[5].title": "Production Cutover Runbook and Operator Handoff Documentation",
    },
}

_FIELD_PATH_LINE_RE = re.compile(r"^- Field path: (.+)$", re.MULTILINE)


class _ScriptedPatchLLM(ILLMClient):
    """Deterministic ILLMClient that returns scripted _FieldPatch values keyed by field_path."""

    def __init__(self, patches_by_path: Dict[str, str]):
        self._patches_by_path = dict(patches_by_path)
        self.called_paths: List[str] = []

    def generate_structured(
        self,
        prompt: str,
        schema: Type[Any],
        system_prompt: Optional[str] = None,
    ) -> Any:
        match = _FIELD_PATH_LINE_RE.search(prompt)
        if match is None:
            raise AssertionError("Resolver prompt did not contain a Field path line.")
        field_path = match.group(1).strip()
        self.called_paths.append(field_path)
        if field_path not in self._patches_by_path:
            raise AssertionError(f"Unexpected retry request for field_path={field_path!r}")
        return _FieldPatch(field_path=field_path, value=self._patches_by_path[field_path])

    def generate_text(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
    ) -> str:
        raise NotImplementedError


def _load_fixture_baseline(fixture_name: str) -> StartupKitBaseline:
    baseline_path = FIXTURES_DIR / fixture_name / "baseline.json"
    data = json.loads(baseline_path.read_text(encoding="utf-8"))
    return StartupKitBaseline.model_validate(data)


def _stub_docs(fixture_name: str) -> List[ExtractedDocument]:
    return [
        ExtractedDocument(
            file_path=Path(f"{fixture_name}_sow.docx"),
            file_name=f"{fixture_name}_sow.docx",
            file_type="docx",
            text_content=f"Stub source text for deterministic RES-04 regression fixture {fixture_name}.",
            metadata={"document_role": "sow"},
        )
    ]


def _severity_counts(report) -> tuple[int, int]:
    errors = sum(1 for f in report.findings if f.severity == "error")
    warnings = sum(1 for f in report.findings if f.severity == "warning")
    return errors, warnings


@pytest.mark.parametrize("fixture_name", FIXTURE_NAMES)
def test_res_04_fixture_regression_no_worse_than_baseline(fixture_name: str):
    """Per-fixture regression: Resolver-assisted runs never exceed no-retry error/warning counts.

    Clean arc_* fixtures must trigger zero LLM retries and produce no escalation_notes;
    non-clean fixtures (mock_sow, no_story_ids, numbered_deliverables) must invoke the retry
    loop and clear their real INV-20 warnings.
    """
    baseline_no_retry = _load_fixture_baseline(fixture_name)
    report_no_retry = validate_and_repair_baseline(baseline_no_retry)
    before_errors, before_warnings = _severity_counts(report_no_retry)

    baseline_for_resolver = copy.deepcopy(_load_fixture_baseline(fixture_name))
    report_initial_for_resolver = validate_and_repair_baseline(baseline_for_resolver)
    llm = _ScriptedPatchLLM(_SCRIPTED_PATCHES_BY_FIXTURE.get(fixture_name, {}))

    _, report_after, escalation_notes = resolve_extraction_findings(
        baseline=baseline_for_resolver,
        validation_report=report_initial_for_resolver,
        documents=_stub_docs(fixture_name),
        llm_client=llm,
        max_retries=2,
    )
    after_errors, after_warnings = _severity_counts(report_after)

    assert after_errors <= before_errors
    assert after_warnings <= before_warnings

    if fixture_name in CLEAN_FIXTURES:
        assert before_errors == 0
        assert before_warnings == 0
        assert llm.called_paths == []
        assert escalation_notes is None
    else:
        expected_paths = set(_SCRIPTED_PATCHES_BY_FIXTURE[fixture_name].keys())
        assert set(llm.called_paths) == expected_paths
        assert before_warnings == len(expected_paths)
        assert after_warnings < before_warnings
        assert after_warnings == 0
        assert escalation_notes is None


def test_res_04_aggregate_regression_across_all_fixtures():
    """Aggregate regression across all FIXTURE_NAMES: total errors/warnings strictly decrease."""
    total_before_errors = 0
    total_before_warnings = 0
    total_after_errors = 0
    total_after_warnings = 0
    total_retry_calls = 0

    for fixture_name in FIXTURE_NAMES:
        base_no_retry = _load_fixture_baseline(fixture_name)
        report_no_retry = validate_and_repair_baseline(base_no_retry)
        be, bw = _severity_counts(report_no_retry)
        total_before_errors += be
        total_before_warnings += bw

        base_resolver = _load_fixture_baseline(fixture_name)
        report_initial = validate_and_repair_baseline(base_resolver)
        llm = _ScriptedPatchLLM(_SCRIPTED_PATCHES_BY_FIXTURE.get(fixture_name, {}))
        _, report_after, _ = resolve_extraction_findings(
            baseline=base_resolver,
            validation_report=report_initial,
            documents=_stub_docs(fixture_name),
            llm_client=llm,
            max_retries=2,
        )
        ae, aw = _severity_counts(report_after)
        total_after_errors += ae
        total_after_warnings += aw
        total_retry_calls += len(llm.called_paths)

    assert total_after_errors <= total_before_errors
    assert total_after_warnings <= total_before_warnings
    assert total_before_warnings == 16
    assert total_after_warnings == 0
    assert total_retry_calls == 16


def test_res_04_pipeline_comparison_no_retry_vs_resolver(
    populated_inputs_dir,
    tmp_path,
    monkeypatch,
):
    """Pipeline-level comparison using StartupKitController.run() with pause_for_review=True."""
    storage_no_retry = LocalReviewStorage(base_dir=tmp_path / "queue_no_retry")
    storage_with_resolver = LocalReviewStorage(base_dir=tmp_path / "queue_with_resolver")

    def _run_once(storage, retry_hook, out_name: str):
        monkeypatch.setattr("src.review_storage.get_review_storage", lambda: storage)
        mock_llm = create_mock_llm_client()
        controller = StartupKitController(
            ingestion_service=IngestionService(),
            llm_client=mock_llm,
            aggregator=BaselineAggregator(),
            doc_writer=DocxGenerator(),
        )
        result = controller.run(
            inputs_dir=populated_inputs_dir,
            output_dir=tmp_path / out_name,
            tier_override="Elevated",
            contract_type_override="Fixed Bid",
            outputs=OutputSelection(kit=True, checklist=True, workbook=True, slides=True),
            pause_for_review=True,
            retry_hook=retry_hook,
        )
        assert result.paused is True
        assert result.run_id is not None
        return storage.get_run(result.run_id)

    def _resolver_hook(baseline, validation_report, documents, llm_client, date_warning):
        # Provide a deterministic patch LLM if any retryable finding appears in the mock run.
        patch_llm = _ScriptedPatchLLM({})
        return resolve_extraction_findings(
            baseline=baseline,
            validation_report=validation_report,
            documents=documents,
            llm_client=patch_llm,
            date_conflict_warning=date_warning,
            max_retries=2,
        )

    run_baseline = _run_once(storage_no_retry, retry_hook=None, out_name="out_no_retry")
    run_resolver = _run_once(
        storage_with_resolver,
        retry_hook=_resolver_hook,
        out_name="out_with_resolver",
    )

    def _stored_counts(stored_run) -> tuple[int, int]:
        findings = stored_run.validation_report.get("findings", [])
        errors = sum(1 for f in findings if f.get("severity") == "error")
        warnings = sum(1 for f in findings if f.get("severity") == "warning")
        return errors, warnings

    before_errors, before_warnings = _stored_counts(run_baseline)
    after_errors, after_warnings = _stored_counts(run_resolver)
    assert after_errors <= before_errors
    assert after_warnings <= before_warnings
