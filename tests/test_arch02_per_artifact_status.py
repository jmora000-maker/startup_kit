"""Unit tests for ARCH-02 per-artifact status, notes, risk flags, and downloads."""

from pathlib import Path
from unittest.mock import patch

from src.core.models import (
    ARTIFACT_KEYS,
    ArtifactState,
    OutputSelection,
    ProjectStartupCharter,
    StartupKitBaseline,
)
from src.generators.scope_baseline.models import (
    ScopeBaselineCritiqueError,
    ScopeBaselineCritiqueFinding,
)
from src.llm.mock_responses import create_mock_llm_client
from src.orchestrator import StartupKitController
from src.review_storage.local import LocalReviewStorage
from src.review_ui import artifact_status
from src.review_ui import facts as review_facts
from tests.deck_bundle import ARC_START, load_baseline


def test_legacy_run_without_artifacts_loads_with_none(tmp_path: Path):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    run_id = storage.create_run(
        project_name="Legacy Project",
        baseline={"project_name": "Legacy Project"},
        validation_report={"findings": []},
    )
    run = storage.get_run(run_id)
    assert run.artifacts is None


def test_local_storage_update_artifact_state_roundtrip(tmp_path: Path):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    run_id = storage.create_run(
        project_name="Artifact Roundtrip",
        baseline={"project_name": "Artifact Roundtrip"},
        validation_report={"findings": []},
    )
    state = ArtifactState(
        status="blocked",
        notes=["Needs Schedule/Workbook first."],
        risk_flag="blocked_dependency",
        files={},
    )
    storage.update_artifact_state(run_id, "deck", state.model_dump(mode="json"))

    loaded = storage.get_run(run_id)
    assert loaded.artifacts is not None
    assert loaded.artifacts["deck"].status == "blocked"
    assert loaded.artifacts["deck"].notes == ["Needs Schedule/Workbook first."]
    assert loaded.artifacts["deck"].risk_flag == "blocked_dependency"


def test_scope_baseline_failure_does_not_abort_workbook_or_deck(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    controller = StartupKitController(llm_client=create_mock_llm_client())
    outputs = OutputSelection(
        kit=False,
        checklist=False,
        workbook=True,
        slides=True,
        client_deck=False,
        scope_baseline=True,
    )
    forced_exc = ScopeBaselineCritiqueError(
        findings=[
            ScopeBaselineCritiqueFinding(
                check_id="BAS-01",
                target="table1",
                retryable=False,
                message="Forced failure for ARCH-02 isolation check.",
            )
        ],
        attempts=2,
    )

    with patch("src.orchestrator.export_scope_baseline", side_effect=forced_exc):
        result = controller.generate_from_baseline(
            baseline=baseline,
            output_dir=tmp_path,
            outputs=outputs,
            start_date=ARC_START,
        )

    assert all(k in result.artifacts for k in ARTIFACT_KEYS)
    assert result.artifacts["scope_baseline"].status == "failed"
    assert "Forced failure for ARCH-02 isolation check." in result.artifacts["scope_baseline"].notes[0]
    assert result.artifacts["schedule"].status == "complete"
    assert result.workbook is not None and result.workbook.file_path.exists()
    assert result.artifacts["deck"].status == "complete"
    assert result.slides is not None and result.slides.file_path.exists()
    assert result.artifacts["raid_log"].status == "skipped"


def test_generate_approved_run_persists_artifacts_and_partial_success(tmp_path: Path):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    baseline = load_baseline("arc_genomics")
    run_id = storage.create_run(
        project_name=baseline.project_name,
        baseline=baseline.model_dump(mode="json"),
        validation_report={"findings": []},
        outputs={
            "kit": False,
            "checklist": False,
            "workbook": True,
            "slides": True,
            "client_deck": False,
            "scope_baseline": True,
        },
    )
    storage.update_status(run_id, "approved", if_state="pending_review")

    forced_exc = RuntimeError("Intentional Scope Baseline failure")
    controller = StartupKitController(llm_client=create_mock_llm_client())

    with patch("src.orchestrator.export_scope_baseline", side_effect=forced_exc):
        refs, result = review_facts.generate_approved_run(
            run_id,
            storage=storage,
            controller=controller,
            start_date=ARC_START,
        )

    run = storage.get_run(run_id)
    assert run.state == "generated"
    assert run.artifacts is not None
    assert run.artifacts["scope_baseline"].status == "failed"
    assert "Intentional Scope Baseline failure" in run.artifacts["scope_baseline"].notes[0]
    assert run.artifacts["schedule"].status == "complete"
    assert run.artifacts["deck"].status == "complete"
    assert result.workbook is not None and result.workbook.file_path.name in refs
    assert result.slides is not None and result.slides.file_path.name in refs


def test_deck_blocked_when_schedule_missing_and_no_silent_build(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    controller = StartupKitController(llm_client=create_mock_llm_client())
    outputs = OutputSelection(
        kit=False,
        checklist=False,
        workbook=False,
        slides=True,
        client_deck=True,
        scope_baseline=False,
    )

    with patch("src.orchestrator.build_workbook_model") as mock_build:
        result = controller.generate_from_baseline(
            baseline=baseline,
            output_dir=tmp_path,
            outputs=outputs,
            start_date=ARC_START,
        )

    mock_build.assert_not_called()
    assert result.artifacts["schedule"].status == "skipped"
    assert result.artifacts["deck"].status == "blocked"
    assert result.slides is None
    assert result.client_deck is None
    assert result.artifacts["deck"].notes


def test_artifact_key_mapping_and_trace_gating():
    assert artifact_status.artifact_key_for_filename("Acme_Scope_Baseline_Fixed_Bid.docx") == "scope_baseline"
    assert artifact_status.artifact_key_for_filename("Acme_Project_Delivery_Workbook.xlsx") == "schedule"
    assert artifact_status.artifact_key_for_filename("Acme_PS_Governance_Kickoff.pptx") == "deck"
    assert artifact_status.artifact_key_for_filename("Acme_Client_Kickoff_Deck.pptx") == "deck"
    assert artifact_status.artifact_key_for_filename("Acme_Deck_Trace_Manifest.json") == "deck"
    assert artifact_status.artifact_key_for_filename("Acme_Startup_Kit.docx") == "kit"
    assert artifact_status.is_trace_file("Acme_Deck_Trace_Manifest.json") is True
    assert artifact_status.is_trace_file("Acme_Project_Delivery_Workbook.xlsx") is False
