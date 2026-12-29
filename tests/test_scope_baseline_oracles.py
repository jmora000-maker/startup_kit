"""BAS-05 regression tests against checked-in golden Scope Baseline oracles."""

import difflib
import zipfile
from pathlib import Path
from unittest.mock import patch

import docx
import pytest

import src.generators.scope_baseline as scope_baseline
from tests.test_htl_115 import _create_mock_baseline
from tests.test_scope_baseline_generator import _create_sample_baseline

ORACLE_DIR = Path(__file__).resolve().parent / "oracles" / "scope_baseline"

ORACLE_CASES = [
    ("fixed_bid", "Fixed Bid", lambda: _create_sample_baseline("Fixed Bid")),
    (
        "time_and_materials",
        "Time and Materials",
        lambda: _create_sample_baseline("Time and Materials"),
    ),
    ("programmatic", "Programmatic", lambda: _create_mock_baseline("Programmatic")),
]


def _extract_docx_text(path: Path) -> list[str]:
    document = docx.Document(path)
    lines = [f"P[{idx}]: {p.text}" for idx, p in enumerate(document.paragraphs)]
    for t_idx, table in enumerate(document.tables):
        for r_idx, row in enumerate(table.rows):
            cells = [cell.text for cell in row.cells]
            lines.append(f"T[{t_idx}]R[{r_idx}]: {cells!r}")
    return lines


@pytest.mark.parametrize(
    ("oracle_name", "expected_variant", "baseline_factory"),
    ORACLE_CASES,
    ids=[case[0] for case in ORACLE_CASES],
)
def test_scope_baseline_matches_golden_oracle(
    tmp_path: Path,
    oracle_name: str,
    expected_variant: str,
    baseline_factory,
):
    """Regenerated deterministic Scope Baseline model and DOCX must match the golden oracle.

    Raw .docx archive bytes are not identical across runs solely because python-docx/zipfile
    stamps each ZIP entry header with the current local date_time. Every uncompressed member
    inside the archive (including word/document.xml, styles, and docProps/core.xml) is
    byte-for-byte identical, so we compare:
      1. Exact ScopeBaselineDocument JSON serialization.
      2. Exact extracted paragraph and table text (readable diff on content drift).
      3. Exact ZIP member names and uncompressed member bytes (ignoring only ZIP timestamps).
    """
    oracle_json_path = ORACLE_DIR / f"{oracle_name}.json"
    oracle_docx_path = ORACLE_DIR / f"{oracle_name}.docx"
    assert oracle_json_path.is_file(), f"Missing golden JSON oracle: {oracle_json_path}"
    assert oracle_docx_path.is_file(), f"Missing golden DOCX oracle: {oracle_docx_path}"

    baseline = baseline_factory()
    real_writer = scope_baseline.write_scope_baseline_docx
    captured_models = []

    def _capture_and_write(model, target_path):
        captured_models.append(model)
        return real_writer(model, target_path)

    with patch.object(
        scope_baseline,
        "write_scope_baseline_docx",
        side_effect=_capture_and_write,
    ):
        result = scope_baseline.export_scope_baseline(
            baseline,
            tmp_path,
            llm_client=None,
        )

    assert result.variant == expected_variant
    assert len(captured_models) == 1

    # 1. Exact pre-render ScopeBaselineDocument JSON match.
    actual_json = captured_models[0].model_dump_json(indent=2)
    expected_json = oracle_json_path.read_text(encoding="utf-8")
    if actual_json != expected_json:
        diff = "".join(
            difflib.unified_diff(
                expected_json.splitlines(keepends=True),
                actual_json.splitlines(keepends=True),
                fromfile=str(oracle_json_path),
                tofile=f"generated/{oracle_name}.json",
            )
        )
        pytest.fail(f"Model JSON does not match golden oracle:\n{diff}")

    # 2. Exact extracted DOCX paragraph and table text match.
    expected_text = _extract_docx_text(oracle_docx_path)
    actual_text = _extract_docx_text(result.file_path)
    if actual_text != expected_text:
        diff = "".join(
            difflib.unified_diff(
                [line + "\n" for line in expected_text],
                [line + "\n" for line in actual_text],
                fromfile=str(oracle_docx_path),
                tofile=str(result.file_path),
            )
        )
        pytest.fail(f"DOCX text does not match golden oracle:\n{diff}")

    # 3. Exact uncompressed ZIP member bytes (tolerates only ZIP entry date_time headers).
    with zipfile.ZipFile(oracle_docx_path) as expected_zip, zipfile.ZipFile(
        result.file_path
    ) as actual_zip:
        expected_members = sorted(expected_zip.namelist())
        actual_members = sorted(actual_zip.namelist())
        assert actual_members == expected_members, (
            f"DOCX ZIP member list mismatch for {oracle_name}"
        )
        for member in expected_members:
            assert actual_zip.read(member) == expected_zip.read(member), (
                f"DOCX ZIP member content mismatch for {oracle_name}: {member}"
            )
