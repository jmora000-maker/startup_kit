"""Unit tests verifying GovernanceDeckResult.model and ClientDeckResult.model exposure (GEN-03)."""

from pathlib import Path

from src.core.outputs import OutputSelection
from src.generators.client_deck import ClientDeckModel, export_client_deck
from src.generators.governance_deck import GovernanceDeckModel, export_governance_deck
from src.llm.mock_responses import create_mock_llm_client
from src.orchestrator import StartupKitController
from tests.deck_bundle import ARC_START, load_baseline


def test_export_governance_deck_exposes_model(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    res = export_governance_deck(baseline, tmp_path)

    assert isinstance(res.model, GovernanceDeckModel)
    assert res.model.project_name == res.project_name
    assert len(res.model.manifest.entries) == res.trace_entries_count


def test_export_client_deck_exposes_model(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    res = export_client_deck(baseline, tmp_path)

    assert isinstance(res.model, ClientDeckModel)
    assert res.model.project_name == res.project_name
    assert len(res.model.manifest.entries) == res.trace_entries_count


def test_generate_from_baseline_exposes_deck_models(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    controller = StartupKitController(llm_client=create_mock_llm_client())
    outputs = OutputSelection(
        kit=False,
        checklist=False,
        workbook=True,
        slides=True,
        client_deck=True,
        scope_baseline=False,
    )

    run_result = controller.generate_from_baseline(
        baseline=baseline,
        output_dir=tmp_path,
        outputs=outputs,
        start_date=ARC_START,
    )

    assert run_result.governance_deck is not None
    assert isinstance(run_result.governance_deck.model, GovernanceDeckModel)
    assert run_result.governance_deck.model.project_name == run_result.governance_deck.project_name
    assert len(run_result.governance_deck.model.manifest.entries) == run_result.governance_deck.trace_entries_count

    assert run_result.client_deck is not None
    assert isinstance(run_result.client_deck.model, ClientDeckModel)
    assert run_result.client_deck.model.project_name == run_result.client_deck.project_name
    assert len(run_result.client_deck.model.manifest.entries) == run_result.client_deck.trace_entries_count
