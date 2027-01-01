"""Extractor for explicit award and start date statements from ingested documents (VAL-11)."""

import re
import logging
from datetime import date, datetime
from typing import List, Optional, Tuple, Sequence
from src.core.models import ExtractedDocument

logger = logging.getLogger(__name__)

_DATE_CAPTURE = r'([A-Za-z]+\s+\d{1,2},?\s*\d{4}|\d{4}-\d{2}-\d{2})'

PREAMBLE_DATE_REGEX = re.compile(
    r'(?:This\s+SOW|This\s+Statement\s+of\s+Work)(?:\s+#?\s*\d+)?'
    r'(?:\s*\([^)]{0,40}\))?'
    r'\s+(?:becomes\s+effective|is\s+made\s+and\s+entered\s+into|is\s+entered\s+into|is\s+executed|shall\s+(?:begin|commence|become\s+effective))'
    r'\s+(?:on|as\s+of)\s+' + _DATE_CAPTURE,
    re.IGNORECASE
)

EFFECTIVE_DATE_LABEL_REGEX = re.compile(
    r'\b(?:SOW\s+Effective\s+Date|Contract\s+Effective\s+Date|Execution\s+Date|Award\s+Date)[:\s]+' + _DATE_CAPTURE,
    re.IGNORECASE
)

START_DATE_STMT_REGEX = re.compile(
    r'\b(?:Estimated\s+Start\s+Date|Project\s+Start\s+Date|Start\s+Date)'
    r'[:\s]+(?:(?:of|is)\s+|for\s+(?:the\s+)?(?:Services|Project|Work|Engagement|SOW)\s+(?:is|will\s+be|shall\s+be)\s+)?'
    + _DATE_CAPTURE,
    re.IGNORECASE
)

END_DATE_STMT_REGEX = re.compile(
    r'\b(?:Estimated\s+Completion\s+Date|Project\s+Completion\s+Date|Estimated\s+End\s+Date|Project\s+End\s+Date|Completion\s+Date|End\s+Date)[:\s]+' + _DATE_CAPTURE,
    re.IGNORECASE
)


def parse_date_string(date_str: str) -> Optional[date]:
    """Parse date from string normalized from statement match."""
    cleaned = re.sub(r'\s+', ' ', date_str).strip()
    formats = [
        "%B %d, %Y",
        "%B %d %Y",
        "%b %d, %Y",
        "%b %d %Y",
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%d/%m/%Y",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            pass
    return None


def extract_stated_award_date(
    documents: Sequence[ExtractedDocument],
) -> Tuple[Optional[date], Optional[str]]:
    """Extract explicit award/start date from ingested documents per VAL-11.

    Returns (extracted_date, warning_message_if_conflict).
    """
    preamble_dates: List[Tuple[date, str, str]] = []
    start_dates: List[Tuple[date, str, str]] = []

    for doc in documents:
        text = doc.text_content or ""
        for m in PREAMBLE_DATE_REGEX.finditer(text):
            d = parse_date_string(m.group(1))
            if d:
                preamble_dates.append((d, m.group(0), doc.file_name))
        for m in EFFECTIVE_DATE_LABEL_REGEX.finditer(text):
            d = parse_date_string(m.group(1))
            if d:
                preamble_dates.append((d, m.group(0), doc.file_name))
        for m in START_DATE_STMT_REGEX.finditer(text):
            d = parse_date_string(m.group(1))
            if d:
                start_dates.append((d, m.group(0), doc.file_name))

    # Determine date according to VAL-11 precedence
    warning_msg: Optional[str] = None
    selected_date: Optional[date] = None

    if preamble_dates:
        selected_date = preamble_dates[0][0]
        if start_dates and start_dates[0][0] != selected_date:
            warning_msg = (
                f"SOW preamble effective date ({selected_date.isoformat()} from '{preamble_dates[0][1]}') "
                f"differs from estimated start date ({start_dates[0][0].isoformat()} from '{start_dates[0][1]}'). "
                f"Governing preamble effective date selected per VAL-11."
            )
            logger.warning(warning_msg)
    elif start_dates:
        selected_date = start_dates[0][0]
        if len(start_dates) > 1 and any(sd[0] != selected_date for sd in start_dates):
            diff_sd = next(sd for sd in start_dates if sd[0] != selected_date)
            warning_msg = (
                f"Multiple start date statements found with differing dates: "
                f"'{start_dates[0][1]}' ({selected_date.isoformat()}) vs '{diff_sd[1]}' ({diff_sd[0].isoformat()}). "
                f"Preferred earlier/primary statement per VAL-11."
            )
            logger.warning(warning_msg)

    return selected_date, warning_msg


def extract_stated_end_date(
    documents: Sequence[ExtractedDocument],
) -> Optional[date]:
    """Extract an explicit engagement completion/end date from ingested documents (MDL-01)."""
    for doc in documents:
        text = doc.text_content or ""
        for m in END_DATE_STMT_REGEX.finditer(text):
            d = parse_date_string(m.group(1))
            if d:
                return d
    return None
