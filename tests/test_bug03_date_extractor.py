"""BUG-03 regression tests for broadened SOW award/start date regex extraction."""

from datetime import date
from pathlib import Path

import pytest

from src.core.models import ExtractedDocument
from src.extractors.date_extractor import extract_stated_award_date
from src.extractors.service import IngestionService

ROOT = Path(__file__).resolve().parent.parent


def _doc(text: str, name: str = "sow.txt") -> ExtractedDocument:
    return ExtractedDocument(
        file_path=Path(name),
        file_name=name,
        file_type="txt",
        metadata={"total_pages": 1},
        text_content=text,
    )


@pytest.mark.parametrize(
    "text,expected",
    [
        # Existing phrasings (no regressions)
        (
            "This Statement of Work # 7 (\u201cSOW\u201d) is executed as of October 29, 2026 (\u201cSOW Effective Date\u201d).",
            date(2026, 10, 29),
        ),
        (
            "This SOW becomes effective on October 19, 2026 (\u201cSOW Effective Date\u201d).",
            date(2026, 10, 19),
        ),
        (
            "This SOW becomes effective on October 12, 2026. Estimated Start Date October 12, 2026.",
            date(2026, 10, 12),
        ),
        # BUG-03: parenthetical alias before "is made and entered into" (Pfizer)
        (
            "This Statement of Work (\u201cSOW\u201d) is made and entered into as of September 21, 2026 (\u201cEffective Date\u201d).",
            date(2026, 9, 21),
        ),
        # BUG-03: "Start Date of <date>" (Pfizer)
        (
            "Desired Milestone based on a Start Date of September 21, 2026:",
            date(2026, 9, 21),
        ),
        # BUG-03: "start date for the Services is <date>" (Carrier / a0713683)
        (
            "The estimated start date for the Services is November 16, 2026.",
            date(2026, 11, 16),
        ),
        # Additional phrasing variations
        (
            "Project Start Date for the Project will be December 1, 2026.",
            date(2026, 12, 1),
        ),
        (
            "This SOW shall commence on January 4, 2027.",
            date(2027, 1, 4),
        ),
        # Negative guard: MSA Agreement date must not match as SOW preamble date
        (
            "Pursuant to the Pfizer Inc - Toptal Services Agreement dated March 18, 2021.",
            None,
        ),
    ],
)
def test_bug03_date_regex_patterns(text: str, expected):
    got, warning = extract_stated_award_date([_doc(text)])
    assert got == expected
    assert warning is None


@pytest.mark.parametrize(
    "rel_path,expected",
    [
        (
            "sow/PGE Toptal SOW 7 - Cloud Migration Assessment + Exhibit A - Oct 26, 2026 (JS approved) clean .pdf",
            date(2026, 10, 29),
        ),
        (
            "sow/THE UNDIVIDE PROJECT - SOW 1 + Exhibit A - MD (clean, MF Approved) (1).pdf",
            date(2026, 10, 19),
        ),
        (
            "sow/Toptal - ARC Genomics Application Implementation SOW   Exhibit A V2 (1).pdf",
            date(2026, 10, 12),
        ),
        (
            "inputs/SOW/Pfizer/pfizer_sow.pdf",
            date(2026, 9, 21),
        ),
        (
            "sow/a0713683-24f7-830f-8361-1b38f7596c22.pdf",
            date(2026, 11, 16),
        ),
        (
            "inputs/SOW/Syngenta/Toptal - ARC Genomics Application Implementation SOW   Exhibit A V2.pdf",
            date(2026, 10, 12),
        ),
    ],
)
def test_bug03_real_sow_pdfs_extract_stated_dates(rel_path: str, expected: date):
    pdf = ROOT / rel_path
    if not pdf.exists():
        pytest.skip(f"Fixture PDF missing: {rel_path}")
    docs = IngestionService().ingest_sources([pdf])
    got, warning = extract_stated_award_date(docs)
    assert got == expected
    assert warning is None
