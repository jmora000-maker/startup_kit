"""Unit tests verifying single WorkbookModel construction and reuse (GEN-02)."""

from pathlib import Path
from unittest.mock import patch

from src.core.outputs import OutputSelection
from src.generators.pmo_workbook import export_pmo_workbook
from src.generators.pmo_workbook import builder as wb_builder
from src.generators.pmo_workbook.rows import WorkbookModel
from src.llm.mock_responses import create_mock_llm_client
from src.orchestrator import StartupKitController
from tests.deck_bundle import ARC_START, load_baseline


def test_export_pmo_workbook_exposes_model(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    res = export_pmo_workbook(baseline, tmp_path, start_date=ARC_START)

    assert isinstance(res.model, WorkbookModel)
    assert len(res.model.schedule_rows) == res.schedule_rows
    assert len(res.model.wbs_rows) == res.wbs_rows
    assert len(res.model.raid_rows) == res.raid_rows


def test_generate_from_baseline_builds_workbook_model_once(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    controller = StartupKitController(llm_client=create_mock_llm_client())
    outputs = OutputSelection(kit=False, checklist=False, workbook=True, slides=True, client_deck=True, scope_baseline=False)

    real_build = wb_builder.build_workbook_model
    calls = []

    def spy_build(*args, **kwargs):
        result = real_build(*args, **kwargs)
        calls.append(result)
        return result

    with (
        patch("src.generators.pmo_workbook.build_workbook_model", side_effect=spy_build),
        patch("src.generators.governance_deck.builder.build_workbook_model", side_effect=spy_build),
        patch("src.generators.client_deck.builder.build_workbook_model", side_effect=spy_build),
        patch("src.orchestrator.build_workbook_model", side_effect=spy_build),
        patch("src.orchestrator.export_governance_deck", wraps=__import__("src.orchestrator", fromlist=["export_governance_deck"]).export_governance_deck) as spy_gov,
        patch("src.orchestrator.export_client_deck", wraps=__import__("src.orchestrator", fromlist=["export_client_deck"]).export_client_deck) as spy_client,
    ):
        run_result = controller.generate_from_baseline(
            baseline=baseline,
            output_dir=tmp_path,
            outputs=outputs,
            start_date=ARC_START,
        )

    assert len(calls) == 1, f"Expected build_workbook_model to be called once, got {len(calls)}"
    assert run_result.workbook is not None
    assert run_result.workbook.model is calls[0]
    assert spy_gov.call_args.kwargs.get("wb") is calls[0]
    assert spy_client.call_args.kwargs.get("wb") is calls[0]


def test_generate_from_baseline_blocks_deck_when_workbook_not_selected(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    controller = StartupKitController(llm_client=create_mock_llm_client())
    outputs = OutputSelection(kit=False, checklist=False, workbook=False, slides=True, client_deck=True, scope_baseline=False)

    real_build = wb_builder.build_workbook_model
    calls = []

    def spy_build(*args, **kwargs):
        result = real_build(*args, **kwargs)
        calls.append(result)
        return result

    with (
        patch("src.generators.pmo_workbook.build_workbook_model", side_effect=spy_build),
        patch("src.generators.governance_deck.builder.build_workbook_model", side_effect=spy_build),
        patch("src.generators.client_deck.builder.build_workbook_model", side_effect=spy_build),
        patch("src.orchestrator.build_workbook_model", side_effect=spy_build),
    ):
        run_result = controller.generate_from_baseline(
            baseline=baseline,
            output_dir=tmp_path,
            outputs=outputs,
            start_date=ARC_START,
        )

    assert run_result.workbook is None
    assert run_result.slides is None
    assert run_result.client_deck is None
    assert len(calls) == 0, f"Expected 0 build_workbook_model calls when workbook is not selected, got {len(calls)}"
    assert run_result.artifacts["deck"].status == "blocked"
    assert run_result.artifacts["schedule"].status == "skipped"


def test_generate_from_baseline_skips_workbook_build_for_programmatic_client_deck(tmp_path: Path):
    baseline = load_baseline("arc_genomics").model_copy(update={"contract_type": "Programmatic"})
    controller = StartupKitController(llm_client=create_mock_llm_client())
    outputs = OutputSelection(kit=False, checklist=False, workbook=True, slides=False, client_deck=True, scope_baseline=False)

    real_build = wb_builder.build_workbook_model
    calls = []

    def spy_build(*args, **kwargs):
        result = real_build(*args, **kwargs)
        calls.append(result)
        return result

    with (
        patch("src.generators.pmo_workbook.build_workbook_model", side_effect=spy_build),
        patch("src.generators.governance_deck.builder.build_workbook_model", side_effect=spy_build),
        patch("src.generators.client_deck.builder.build_workbook_model", side_effect=spy_build),
        patch("src.orchestrator.build_workbook_model", side_effect=spy_build),
    ):
        run_result = controller.generate_from_baseline(
            baseline=baseline,
            output_dir=tmp_path,
            outputs=outputs,
            start_date=ARC_START,
        )

    assert run_result.workbook is None
    assert len(calls) == 0, f"Expected 0 build_workbook_model calls for Programmatic client deck, got {len(calls)}"
