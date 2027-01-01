"""Regression tests confirming deck traceability validators are wired into export paths."""

from datetime import date
from pathlib import Path
from unittest.mock import patch

import pptx
import pytest

from src.core.models import ValidationFinding
from src.generators.client_deck import (
    check_client_deck_traceability,
    export_client_deck,
)
from src.generators.governance_deck import (
    check_governance_deck_traceability,
    export_governance_deck,
)
from src.generators.pmo_workbook.builder import build_workbook_model
from tests.deck_bundle import load_baseline
from tests.test_invariants import FIXTURE_NAMES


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


def test_export_client_deck_runs_validator_for_programmatic(tmp_path: Path):
    baseline = load_baseline("arc_genomics").model_copy(update={"contract_type": "Programmatic"})

    result = export_client_deck(baseline, tmp_path / "client_prog")

    assert result.file_path.exists()
    assert result.manifest_path.exists()
    assert check_client_deck_traceability(baseline, result.file_path, manifest_path=result.manifest_path) == []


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


def test_export_governance_deck_runs_validator_for_programmatic(tmp_path: Path):
    baseline = load_baseline("arc_genomics").model_copy(update={"contract_type": "Programmatic"})

    result = export_governance_deck(baseline, tmp_path / "gov_prog")

    assert result.file_path.exists()
    assert result.manifest_path.exists()
    assert check_governance_deck_traceability(result.model, result.file_path) == []


@pytest.mark.parametrize("fixture_name", FIXTURE_NAMES)
def test_programmatic_oracle_fixtures_pass_both_validators(tmp_path: Path, fixture_name: str):
    baseline = load_baseline(fixture_name).model_copy(update={"contract_type": "Programmatic"})
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))

    client_res = export_client_deck(baseline, tmp_path / f"{fixture_name}_client", wb=wb)
    assert check_client_deck_traceability(baseline, client_res.file_path, manifest_path=client_res.manifest_path) == []

    gov_res = export_governance_deck(baseline, tmp_path / f"{fixture_name}_gov", wb=wb)
    assert check_governance_deck_traceability(gov_res.model, gov_res.file_path) == []


def test_broken_programmatic_governance_deck_is_caught(tmp_path: Path):
    baseline = load_baseline("arc_genomics").model_copy(update={"contract_type": "Programmatic"})
    result = export_governance_deck(baseline, tmp_path / "gov_prog_broken")

    prs = pptx.Presentation(str(result.file_path))
    # Inject stale "Sprint sign-off" text and a standalone pill number on Slide 2
    s2 = prs.slides[1]
    tb = s2.shapes.add_textbox(0, 0, 1000000, 500000)
    tb.text_frame.text = "Sprint sign-off"
    pill = s2.shapes.add_textbox(0, 500000, 500000, 500000)
    pill.text_frame.text = "01"
    # Inject leftover "against the not-to-exceed" text on Slide 8
    tb8 = prs.slides[7].shapes.add_textbox(0, 0, 1000000, 500000)
    tb8.text_frame.text = "Hours billed against the not-to-exceed limit"
    broken_path = result.file_path.with_name(f"{result.file_path.stem}_broken.pptx")
    # Copy companion trace manifest so only content errors trigger
    broken_manifest = broken_path.with_name(f"{broken_path.stem}.trace.json")
    broken_manifest.write_text(result.manifest_path.read_text(encoding="utf-8"), encoding="utf-8")
    prs.save(str(broken_path))

    errors = check_governance_deck_traceability(result.model, broken_path)
    assert any("Sprint sign-off" in e for e in errors)
    assert any("pill number" in e and "01" in e for e in errors)
    assert any("against the not-to-exceed" in e for e in errors)


def test_broken_programmatic_client_deck_is_caught(tmp_path: Path):
    baseline = load_baseline("arc_genomics").model_copy(update={"contract_type": "Programmatic"})
    result = export_client_deck(baseline, tmp_path / "client_prog_broken")

    prs = pptx.Presentation(str(result.file_path))
    # Re-introduce forbidden "Talent PM" on Slide 3
    tb3 = prs.slides[2].shapes.add_textbox(0, 0, 1000000, 500000)
    tb3.text_frame.text = "Talent PM"
    # Remove "two-week sprints" from the Programmatic approach slide (Slide 8 + offset)
    tmpl_len = len(pptx.Presentation("templates/Project Kickoff Deck_TEMPLATE.pptx").slides)
    offset = max(0, len(prs.slides) - tmpl_len)
    s8 = prs.slides[7 + offset]
    for sh in s8.shapes:
        if sh.has_text_frame and "two-week sprints" in sh.text_frame.text.lower():
            sh.text_frame.text = "Waterfall delivery"
    broken_path = result.file_path.with_name(f"{result.file_path.stem}_broken.pptx")
    broken_manifest = broken_path.with_name(f"{broken_path.stem}.trace.json")
    broken_manifest.write_text(result.manifest_path.read_text(encoding="utf-8"), encoding="utf-8")
    prs.save(str(broken_path))

    findings = check_client_deck_traceability(baseline, broken_path, manifest_path=broken_manifest)
    msgs = [f.message for f in findings]
    assert any("Talent PM" in m for m in msgs)
    assert any("two-week sprints" in m for m in msgs)
