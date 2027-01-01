"""Regression tests confirming deck traceability validators are wired into export paths."""

from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from src.core.models import ValidationFinding
from src.generators.client_deck import export_client_deck
from src.generators.governance_deck import export_governance_deck
from src.generators.pmo_workbook.builder import build_workbook_model
from tests.deck_bundle import load_baseline


def test_export_client_deck_passes_with_real_validator(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))

    result = export_client_deck(baseline, tmp_path / "client_ok", wb=wb)

    assert result.file_path.exists()
    assert result.manifest_path.exists()


def test_export_client_deck_unlinks_and_raises_on_validator_failure(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    out_dir = tmp_path / "client_fail"

    fake_finding = ValidationFinding(
        invariant_id="INV-29",
        severity="error",
        message="Simulated boilerplate drift",
    )
    with patch(
        "src.generators.client_deck.check_client_deck_traceability",
        return_value=[fake_finding],
    ) as mock_validator:
        with pytest.raises(ValueError, match="INV-29: Simulated boilerplate drift"):
            export_client_deck(baseline, out_dir, wb=wb)

    mock_validator.assert_called_once()
    assert list(out_dir.glob("*.pptx")) == []


def test_export_client_deck_skips_project_validator_for_programmatic(tmp_path: Path):
    baseline = load_baseline("arc_genomics").model_copy(update={"contract_type": "Programmatic"})

    with patch("src.generators.client_deck.check_client_deck_traceability") as mock_validator:
        result = export_client_deck(baseline, tmp_path / "client_prog")

    mock_validator.assert_not_called()
    assert result.file_path.exists()


def test_export_governance_deck_passes_with_real_validator(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))

    result = export_governance_deck(baseline, tmp_path / "gov_ok", wb=wb)

    assert result.file_path.exists()
    assert result.manifest_path.exists()


def test_export_governance_deck_unlinks_and_raises_on_validator_failure(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    out_dir = tmp_path / "gov_fail"

    with patch(
        "src.generators.governance_deck.check_governance_deck_traceability",
        return_value=["Simulated governance error"],
    ) as mock_validator:
        with pytest.raises(ValueError, match="Simulated governance error"):
            export_governance_deck(baseline, out_dir, wb=wb)

    mock_validator.assert_called_once()
    assert list(out_dir.glob("*.pptx")) == []


def test_export_governance_deck_skips_project_validator_for_programmatic(tmp_path: Path):
    baseline = load_baseline("arc_genomics").model_copy(update={"contract_type": "Programmatic"})

    with patch("src.generators.governance_deck.check_governance_deck_traceability") as mock_validator:
        result = export_governance_deck(baseline, tmp_path / "gov_prog")

    mock_validator.assert_not_called()
    assert result.file_path.exists()
