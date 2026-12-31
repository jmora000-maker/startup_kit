"""BAS-12: Extraction-fidelity audit verifying numeric and dated baseline claims against source documents.

Implements the GEN-06 extraction-time half of grounding checks:
- Builds a typed SourceClaimIndex from ingested ExtractedDocument objects tagged by role ("sow" vs "supporting").
- Audits in-scope numeric/dated baseline fields across four provenance outcomes:
  - ``grounded_primary``: claim matches a primary SOW document (clean pass, no finding).
  - ``grounded_supporting``: claim matches only a supporting document and the SOW is silent (warning).
  - ``grounded_supporting_but_conflicts_with_sow``: claim matches a supporting document, but the SOW
    states a different value for the same claim/field (error — contractual precedence violation).
  - ``ungrounded``: claim matches neither SOW nor supporting documents (warning).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Sequence, Set, Tuple

from src.core.models import (
    CommercialGuardrail,
    ExtractedDocument,
    StartupKitBaseline,
    ValidationFinding,
)
from src.llm.validation import _FIXED_BID_GUARDRAIL_DEFAULTS

# Named tolerance constant validated against real SOW vs. review_queue baseline figures:
# - ARC Genomics (6 figures), PGE OCP (1 figure), Undivide/Pilot-Ready (6 figures), InnFACT (6 figures): all 0.00% delta
# - InnFACT rounded monthly estimate ($1,000/mo vs. ≈$1,054): -5.12% delta (passes)
# - Smart Home LLM-invented escalation figure ($13,838 vs. $12,580): +10.00% delta (flagged)
DEFAULT_AMOUNT_TOLERANCE_PCT: float = 0.07

# Minimum combined source text length before warning about an incomplete corpus.
MIN_CORPUS_CHARS: int = 100

PROVENANCE_GROUNDED_PRIMARY = "grounded_primary"
PROVENANCE_GROUNDED_SUPPORTING = "grounded_supporting"
PROVENANCE_SUPPORTING_CONFLICTS_SOW = "grounded_supporting_but_conflicts_with_sow"
PROVENANCE_UNGROUNDED = "ungrounded"

_COMMERCIAL_GUARDRAIL_MODEL_DEFAULTS: Dict[str, str] = {
    name: field_info.default
    for name, field_info in CommercialGuardrail.model_fields.items()
    if isinstance(field_info.default, str)
}

_SKIP_EXACT_VALUES: Set[str] = {
    "",
    "tbd",
    "n/a",
    "na",
    "none",
    "none specified",
    "[confirmation required]",
}

_MONTH_MAP: Dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_ONES: Dict[str, int] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS: Dict[str, int] = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}

_WORD_NUM_PART = (
    r"(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[-\s]+(?:one|two|three|four|five|six|seven|eight|nine))?"
    r"|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen"
    r"|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
)

_PERIOD_NORMALIZATION: Dict[str, str] = {
    "hr": "hour", "hrs": "hour", "hour": "hour", "hours": "hour", "hourly": "hour",
    "wk": "week", "wks": "week", "week": "week", "weeks": "week", "weekly": "week",
    "mo": "month", "mos": "month", "month": "month", "months": "month", "monthly": "month",
    "yr": "year", "yrs": "year", "year": "year", "years": "year", "annual": "year", "annually": "year",
}

_DURATION_UNIT_NORMALIZATION: Dict[str, str] = {
    "day": "day", "days": "day",
    "week": "week", "weeks": "week", "wk": "week", "wks": "week",
    "sprint": "sprint", "sprints": "sprint",
    "hour": "hour", "hours": "hour", "hr": "hour", "hrs": "hour",
    "month": "month", "months": "month", "mo": "month", "mos": "month",
    "year": "year", "years": "year", "yr": "year", "yrs": "year",
}

# Domain anchor keywords used to decide whether a SOW claim talks about the same concept as a supporting claim.
_CONFLICT_ANCHOR_KEYWORDS: Tuple[str, ...] = (
    "fee", "rate", "cap", "nte", "not-to-exceed", "budget", "cost", "price", "retainer",
    "prepay", "prepayment", "deposit", "invoice", "billing",
    "escalation", "variance", "burn", "threshold", "margin",
    "review", "acceptance", "approval", "warranty", "dispute", "rework", "turnaround",
    "start", "end", "completion", "deadline", "target", "award", "effective", "term",
    "milestone", "delivery", "schedule", "kickoff", "sprint",
)

_CURRENCY_RE = re.compile(
    r"(?:USD\s*|\$)\s*(\d[\d,]*(?:\.\d+)?)\s*"
    r"((?:thousand|million)\b|[kKmM](?![a-zA-Z]))?"
    r"(?:\s*(?:/|per\s+)(hr|hour|wk|week|mo|month|yr|year)s?\b)?",
    re.IGNORECASE,
)

_PERCENT_RANGE_RE = re.compile(
    r"(?<![a-zA-Z0-9])(\d+(?:\.\d+)?)\s*[-–—]\s*(\d+(?:\.\d+)?)\s*(?:%|percent\b)",
    re.IGNORECASE,
)

_PERCENT_SINGLE_RE = re.compile(
    r"(?<![a-zA-Z0-9])(\d+(?:\.\d+)?)\s*\)?\s*(?:%|percent\b)",
    re.IGNORECASE,
)

_PERCENT_WORD_RE = re.compile(
    rf"\b({_WORD_NUM_PART})(?:\s*\(\s*\d+(?:\.\d+)?\s*%?\s*\))?\s*%|\b({_WORD_NUM_PART})\s+(?:\(\s*\d+(?:\.\d+)?\s*\)\s*)?percent\b",
    re.IGNORECASE,
)

_DURATION_NUMERIC_RE = re.compile(
    r"(?<![A-Za-z0-9\-])(\d+(?:\.\d+)?)\s*(?:[-–—]\s*(\d+(?:\.\d+)?)\s*)?"
    r"\)?\s*"
    r"(?:(?:business|working|calendar)\s+)?"
    r"(days?|weeks?|wks?|sprints?|hours?|hrs?|months?|mos?|years?|yrs?)\b",
    re.IGNORECASE,
)

_DURATION_WORD_RE = re.compile(
    rf"\b({_WORD_NUM_PART})\s+(?:\(\s*\d+(?:\.\d+)?\s*\)\s*)?"
    r"(?:(?:business|working|calendar)\s+)?"
    r"(days?|weeks?|wks?|sprints?|hours?|hrs?|months?|mos?|years?|yrs?)\b",
    re.IGNORECASE,
)

_DATE_ISO_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_DATE_US_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_DATE_MONTH_FIRST_RE = re.compile(
    r"\b(" + "|".join(_MONTH_MAP.keys()) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b",
    re.IGNORECASE,
)
_DATE_DAY_FIRST_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(_MONTH_MAP.keys()) + r")\.?,?\s+(\d{4})\b",
    re.IGNORECASE,
)

_ID_PREFIX_RE = re.compile(r"\b(?:DEL|MS|DEP|DEC|ACT|WP|ASM|RISK|ISSUE|G01|SOW|CHK|INV|VAL|BAS|HTL)-\d+\b", re.IGNORECASE)


def _parse_word_number(text: str) -> Optional[float]:
    cleaned = re.sub(r"[-\s]+", " ", text.strip().lower())
    if cleaned in _ONES:
        return float(_ONES[cleaned])
    if cleaned in _TENS:
        return float(_TENS[cleaned])
    parts = cleaned.split()
    if len(parts) == 2 and parts[0] in _TENS and parts[1] in _ONES:
        return float(_TENS[parts[0]] + _ONES[parts[1]])
    return None


def _context_window(text: str, start: int, end: int, radius: int = 80) -> str:
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    return text[lo:hi].lower()


def _extract_anchors(context: str) -> Set[str]:
    lower = context.lower()
    return {kw for kw in _CONFLICT_ANCHOR_KEYWORDS if re.search(rf"\b{re.escape(kw)}\b", lower)}


_FIELD_PATH_ANCHORS: Dict[str, Set[str]] = {
    "budget_baseline": {"budget", "cap", "nte", "fee", "cost", "price", "retainer"},
    "escalation_threshold": {"escalation", "threshold", "variance", "burn", "cap", "nte"},
    "change_control_trigger": {"threshold", "variance", "schedule", "turnaround", "review"},
    "billing_consumption_assumption": {"billing", "invoice", "prepay", "prepayment", "deposit", "fee", "cap"},
    "staffing_assumption": {"rate", "fee", "retainer"},
    "commercial_exposure_note": {"cap", "nte", "margin", "burn", "prepay", "prepayment", "fee"},
    "variance_indicator": {"variance", "threshold", "margin"},
    "review_window": {"review", "acceptance", "approval", "turnaround"},
    "rejection_rework_path": {"rework", "review", "acceptance", "turnaround"},
    "submission_target_date": {"target", "deadline", "delivery", "completion", "milestone", "schedule"},
    "external_date": {"milestone", "deadline", "completion", "target", "delivery", "schedule", "end"},
    "required_validation_date": {"deadline", "target", "schedule"},
    "due_date": {"deadline", "target", "schedule"},
    "decision_date": {"deadline", "target", "schedule"},
    "onboarding_completion_date": {"start", "kickoff", "completion", "schedule"},
    "sow_awarded_date": {"award", "effective", "start"},
    "original_sow_start_date": {"start", "effective", "kickoff"},
    "approval_expectations": {"approval", "acceptance", "review", "warranty", "dispute"},
}


def _combined_anchors(claim_context: str, field_path: str, supporting_context: str = "") -> Set[str]:
    anchors = _extract_anchors(claim_context)
    if supporting_context:
        anchors |= _extract_anchors(supporting_context)
    leaf = field_path.rsplit(".", 1)[-1].split("[", 1)[0]
    anchors |= _FIELD_PATH_ANCHORS.get(leaf, set())
    return anchors


@dataclass(frozen=True)
class CurrencyClaim:
    raw: str
    value: float
    period: Optional[str] = None
    context: str = ""


@dataclass(frozen=True)
class PercentClaim:
    raw: str
    low: float
    high: float
    context: str = ""


@dataclass(frozen=True)
class DurationClaim:
    raw: str
    value: float
    unit_category: str
    context: str = ""


@dataclass(frozen=True)
class DateClaim:
    raw: str
    value: date
    context: str = ""


@dataclass
class DocumentClaims:
    currency: List[CurrencyClaim] = field(default_factory=list)
    percentages: List[PercentClaim] = field(default_factory=list)
    durations: List[DurationClaim] = field(default_factory=list)
    dates: List[DateClaim] = field(default_factory=list)
    raw_text: str = ""

    def extend(self, other: "DocumentClaims") -> None:
        self.currency.extend(other.currency)
        self.percentages.extend(other.percentages)
        self.durations.extend(other.durations)
        self.dates.extend(other.dates)
        if other.raw_text:
            self.raw_text = f"{self.raw_text}\n{other.raw_text}" if self.raw_text else other.raw_text


@dataclass
class SourceClaimIndex:
    """Typed claim index partitioned by document provenance role ('sow' vs 'supporting')."""

    primary: DocumentClaims = field(default_factory=DocumentClaims)
    supporting: DocumentClaims = field(default_factory=DocumentClaims)
    corpus_roles: List[str] = field(default_factory=list)
    total_chars: int = 0

    @property
    def has_primary(self) -> bool:
        return "sow" in self.corpus_roles

    @property
    def has_supporting(self) -> bool:
        return "supporting" in self.corpus_roles


def extract_claims_from_text(text: str) -> DocumentClaims:
    """Extract normalized typed claims (currency, percentages, durations, dates) from free text."""
    claims = DocumentClaims(raw_text=text or "")
    if not text:
        return claims

    # 1. Currency claims
    for m in _CURRENCY_RE.finditer(text):
        raw_num = m.group(1).replace(",", "")
        try:
            value = float(raw_num)
        except ValueError:
            continue
        suffix = (m.group(2) or "").lower()
        if suffix in ("k", "thousand"):
            value *= 1_000.0
        elif suffix in ("m", "million"):
            value *= 1_000_000.0
        if value == 0.0:
            # Definitional $0 / $0.00 is not a contractual claim to flag.
            continue
        period = _PERIOD_NORMALIZATION.get((m.group(3) or "").lower())
        if period is None:
            # Check trailing short window for "per month" / "monthly" / "per week" / "hourly"
            trailing = text[m.end(): min(len(text), m.end() + 20)].lower()
            period_match = re.match(
                r"\s*(?:per\s+|/\s*)?(hr|hrs|hour|hours|hourly|wk|wks|week|weeks|weekly|mo|mos|month|months|monthly|yr|yrs|year|years|annually)\b",
                trailing,
            )
            if period_match:
                period = _PERIOD_NORMALIZATION.get(period_match.group(1))
        claims.currency.append(
            CurrencyClaim(
                raw=m.group(0).strip(),
                value=value,
                period=period,
                context=_context_window(text, m.start(), m.end()),
            )
        )

    # 2. Percentage claims (ranges first so "80-90%" isn't double-counted as bare "90%")
    pct_spans: List[Tuple[int, int]] = []
    for m in _PERCENT_RANGE_RE.finditer(text):
        lo, hi = float(m.group(1)), float(m.group(2))
        if lo > hi:
            lo, hi = hi, lo
        pct_spans.append((m.start(), m.end()))
        claims.percentages.append(
            PercentClaim(
                raw=m.group(0).strip(),
                low=lo,
                high=hi,
                context=_context_window(text, m.start(), m.end()),
            )
        )
    for m in _PERCENT_SINGLE_RE.finditer(text):
        if any(s <= m.start() and m.end() <= e for s, e in pct_spans):
            continue
        val = float(m.group(1))
        claims.percentages.append(
            PercentClaim(
                raw=m.group(0).strip(),
                low=val,
                high=val,
                context=_context_window(text, m.start(), m.end()),
            )
        )
    for m in _PERCENT_WORD_RE.finditer(text):
        word = m.group(1) or m.group(2)
        if not word:
            continue
        val = _parse_word_number(word)
        if val is None:
            continue
        claims.percentages.append(
            PercentClaim(
                raw=m.group(0).strip(),
                low=val,
                high=val,
                context=_context_window(text, m.start(), m.end()),
            )
        )

    # 3. Duration / threshold claims (ignore ID tokens like DEL-01)
    id_spans = [(m.start(), m.end()) for m in _ID_PREFIX_RE.finditer(text)]
    dur_spans: List[Tuple[int, int]] = []
    for m in _DURATION_NUMERIC_RE.finditer(text):
        if any(s <= m.start() < e for s, e in id_spans):
            continue
        unit_cat = _DURATION_UNIT_NORMALIZATION.get(m.group(3).lower())
        if not unit_cat:
            continue
        dur_spans.append((m.start(), m.end()))
        ctx = _context_window(text, m.start(), m.end())
        val1 = float(m.group(1))
        claims.durations.append(
            DurationClaim(raw=m.group(0).strip(), value=val1, unit_category=unit_cat, context=ctx)
        )
        if m.group(2):
            val2 = float(m.group(2))
            claims.durations.append(
                DurationClaim(raw=m.group(0).strip(), value=val2, unit_category=unit_cat, context=ctx)
            )
    for m in _DURATION_WORD_RE.finditer(text):
        if any(s <= m.start() and m.end() <= e for s, e in dur_spans):
            continue
        val = _parse_word_number(m.group(1))
        unit_cat = _DURATION_UNIT_NORMALIZATION.get(m.group(2).lower())
        if val is None or not unit_cat:
            continue
        claims.durations.append(
            DurationClaim(
                raw=m.group(0).strip(),
                value=val,
                unit_category=unit_cat,
                context=_context_window(text, m.start(), m.end()),
            )
        )

    # 4. Calendar dates
    def _add_date(raw: str, y: int, mo: int, d: int, start: int, end: int) -> None:
        try:
            dt = date(y, mo, d)
        except ValueError:
            return
        claims.dates.append(DateClaim(raw=raw.strip(), value=dt, context=_context_window(text, start, end)))

    for m in _DATE_ISO_RE.finditer(text):
        _add_date(m.group(0), int(m.group(1)), int(m.group(2)), int(m.group(3)), m.start(), m.end())
    for m in _DATE_US_RE.finditer(text):
        _add_date(m.group(0), int(m.group(3)), int(m.group(1)), int(m.group(2)), m.start(), m.end())
    for m in _DATE_MONTH_FIRST_RE.finditer(text):
        mo = _MONTH_MAP.get(m.group(1).lower().rstrip("."))
        if mo:
            _add_date(m.group(0), int(m.group(3)), mo, int(m.group(2)), m.start(), m.end())
    for m in _DATE_DAY_FIRST_RE.finditer(text):
        mo = _MONTH_MAP.get(m.group(2).lower().rstrip("."))
        if mo:
            _add_date(m.group(0), int(m.group(3)), mo, int(m.group(1)), m.start(), m.end())

    return claims


def build_source_claim_index(documents: Sequence[ExtractedDocument]) -> SourceClaimIndex:
    """Build a role-partitioned SourceClaimIndex from ingested ExtractedDocument instances."""
    index = SourceClaimIndex()
    roles_seen: List[str] = []
    for doc in documents:
        text = getattr(doc, "text_content", "") or ""
        index.total_chars += len(text)
        metadata = getattr(doc, "metadata", None) or {}
        role = str(metadata.get("document_role") or "sow").strip().lower()
        if role != "supporting":
            role = "sow"
        if role not in roles_seen:
            roles_seen.append(role)
        parsed = extract_claims_from_text(text)
        if role == "supporting":
            index.supporting.extend(parsed)
        else:
            index.primary.extend(parsed)
    index.corpus_roles = roles_seen
    return index


def _currency_matches(claim: CurrencyClaim, candidate: CurrencyClaim, tolerance_pct: float) -> bool:
    if claim.period and candidate.period and claim.period != candidate.period:
        return False
    if candidate.value == 0.0:
        return claim.value == 0.0
    rel_diff = abs(claim.value - candidate.value) / abs(candidate.value)
    return rel_diff <= tolerance_pct


def _percent_matches(claim: PercentClaim, candidates: Sequence[PercentClaim]) -> bool:
    cand_values: Set[float] = set()
    for c in candidates:
        cand_values.add(c.low)
        cand_values.add(c.high)
    if claim.low == claim.high:
        return claim.low in cand_values
    # For a range (e.g. 80-90%), both endpoints must be grounded in source.
    return claim.low in cand_values and claim.high in cand_values


def _duration_matches(claim: DurationClaim, candidates: Sequence[DurationClaim]) -> bool:
    return any(c.unit_category == claim.unit_category and c.value == claim.value for c in candidates)


def _date_matches(claim: DateClaim, candidates: Sequence[DateClaim]) -> bool:
    return any(c.value == claim.value for c in candidates)


def _find_currency_sow_conflict(
    claim: CurrencyClaim,
    primary_claims: Sequence[CurrencyClaim],
    field_path: str,
    supporting_context: str = "",
) -> Optional[CurrencyClaim]:
    claim_anchors = _combined_anchors(claim.context, field_path, supporting_context)
    for c in primary_claims:
        if c.value == claim.value:
            continue
        if claim.period and c.period:
            if claim.period == c.period:
                return c
            continue
        c_anchors = _extract_anchors(c.context)
        if claim_anchors and c_anchors and (claim_anchors & c_anchors):
            return c
        if not claim.period and not c.period and c.value > 0 and claim.value > 0:
            ratio = claim.value / c.value
            if 0.2 <= ratio <= 5.0:
                return c
    return None


def _find_percent_sow_conflict(
    claim: PercentClaim,
    primary_claims: Sequence[PercentClaim],
    field_path: str,
    supporting_context: str = "",
) -> Optional[PercentClaim]:
    if not primary_claims:
        return None
    claim_anchors = _combined_anchors(claim.context, field_path, supporting_context)
    for c in primary_claims:
        c_anchors = _extract_anchors(c.context)
        if claim_anchors and c_anchors and (claim_anchors & c_anchors):
            return c
    return primary_claims[0]


def _find_duration_sow_conflict(
    claim: DurationClaim,
    primary_claims: Sequence[DurationClaim],
    field_path: str,
    supporting_context: str = "",
) -> Optional[DurationClaim]:
    same_unit = [c for c in primary_claims if c.unit_category == claim.unit_category]
    if not same_unit:
        return None
    claim_anchors = _combined_anchors(claim.context, field_path, supporting_context)
    for c in same_unit:
        c_anchors = _extract_anchors(c.context)
        if claim_anchors and c_anchors and (claim_anchors & c_anchors):
            return c
    return None


def _find_date_sow_conflict(
    claim: DateClaim,
    primary_claims: Sequence[DateClaim],
    field_path: str,
    supporting_context: str = "",
) -> Optional[DateClaim]:
    if not primary_claims:
        return None
    claim_anchors = _combined_anchors(claim.context, field_path, supporting_context)
    if not claim_anchors:
        return None
    for c in primary_claims:
        if c.value == claim.value:
            continue
        c_anchors = _extract_anchors(c.context)
        if c_anchors and (claim_anchors & c_anchors):
            return c
    return None


def _classify_currency(
    claim: CurrencyClaim,
    index: SourceClaimIndex,
    tolerance_pct: float,
    field_path: str = "",
) -> Tuple[str, Optional[str]]:
    if any(_currency_matches(claim, c, tolerance_pct) for c in index.primary.currency):
        return PROVENANCE_GROUNDED_PRIMARY, None
    sup_match = next((c for c in index.supporting.currency if _currency_matches(claim, c, tolerance_pct)), None)
    if sup_match is not None:
        conflict = _find_currency_sow_conflict(claim, index.primary.currency, field_path, sup_match.context)
        if conflict is not None:
            return PROVENANCE_SUPPORTING_CONFLICTS_SOW, conflict.raw
        return PROVENANCE_GROUNDED_SUPPORTING, None
    return PROVENANCE_UNGROUNDED, None


def _classify_percent(
    claim: PercentClaim,
    index: SourceClaimIndex,
    field_path: str = "",
) -> Tuple[str, Optional[str]]:
    if _percent_matches(claim, index.primary.percentages):
        return PROVENANCE_GROUNDED_PRIMARY, None
    if _percent_matches(claim, index.supporting.percentages):
        sup_match = next((c for c in index.supporting.percentages if _percent_matches(claim, [c])), None)
        conflict = _find_percent_sow_conflict(
            claim, index.primary.percentages, field_path, sup_match.context if sup_match else ""
        )
        if conflict is not None:
            return PROVENANCE_SUPPORTING_CONFLICTS_SOW, conflict.raw
        return PROVENANCE_GROUNDED_SUPPORTING, None
    return PROVENANCE_UNGROUNDED, None


def _classify_duration(
    claim: DurationClaim,
    index: SourceClaimIndex,
    field_path: str = "",
) -> Tuple[str, Optional[str]]:
    if _duration_matches(claim, index.primary.durations):
        return PROVENANCE_GROUNDED_PRIMARY, None
    sup_match = next((c for c in index.supporting.durations if _duration_matches(claim, [c])), None)
    if sup_match is not None:
        conflict = _find_duration_sow_conflict(claim, index.primary.durations, field_path, sup_match.context)
        if conflict is not None:
            return PROVENANCE_SUPPORTING_CONFLICTS_SOW, conflict.raw
        return PROVENANCE_GROUNDED_SUPPORTING, None
    return PROVENANCE_UNGROUNDED, None


def _classify_date(
    claim: DateClaim,
    index: SourceClaimIndex,
    field_path: str = "",
) -> Tuple[str, Optional[str]]:
    if _date_matches(claim, index.primary.dates):
        return PROVENANCE_GROUNDED_PRIMARY, None
    sup_match = next((c for c in index.supporting.dates if _date_matches(claim, [c])), None)
    if sup_match is not None:
        conflict = _find_date_sow_conflict(claim, index.primary.dates, field_path, sup_match.context)
        if conflict is not None:
            return PROVENANCE_SUPPORTING_CONFLICTS_SOW, conflict.raw
        return PROVENANCE_GROUNDED_SUPPORTING, None
    return PROVENANCE_UNGROUNDED, None


def _should_skip_value(value: Optional[str], field_path: str) -> bool:
    if value is None:
        return True
    cleaned = str(value).strip()
    if cleaned.lower() in _SKIP_EXACT_VALUES:
        return True
    if cleaned.startswith("[CONFIRMATION REQUIRED") or cleaned.startswith("[UNASSIGNED"):
        return True
    if field_path.startswith("commercial_guardrails."):
        attr = field_path.split(".", 1)[1]
        if cleaned == _COMMERCIAL_GUARDRAIL_MODEL_DEFAULTS.get(attr):
            return True
        if cleaned == _FIXED_BID_GUARDRAIL_DEFAULTS.get(attr):
            return True
    return False


def _collect_audited_fields(baseline: StartupKitBaseline) -> List[Tuple[str, str]]:
    """Return (field_path, text_value) pairs for all in-scope numeric/dated baseline fields."""
    fields: List[Tuple[str, str]] = []

    def _add(path: str, raw: object) -> None:
        if raw is None:
            return
        if isinstance(raw, date):
            text = raw.isoformat()
        else:
            text = str(raw)
        if not _should_skip_value(text, path):
            fields.append((path, text))

    # Commercial guardrails
    cg = baseline.commercial_guardrails
    if cg is not None:
        for attr in (
            "budget_baseline",
            "escalation_threshold",
            "change_control_trigger",
            "billing_consumption_assumption",
            "staffing_assumption",
            "commercial_exposure_note",
            "variance_indicator",
            "contract_type_implication",
        ):
            _add(f"commercial_guardrails.{attr}", getattr(cg, attr, None))

    # Deliverables (skip internal_buffer_date elsewhere)
    for i, d in enumerate(baseline.deliverables or []):
        _add(f"deliverables[{i}].submission_target_date", d.submission_target_date)
        _add(f"deliverables[{i}].review_window", d.review_window)
        _add(f"deliverables[{i}].rejection_rework_path", d.rejection_rework_path)

    # Milestones (external_date only; internal_buffer_date is derived)
    for i, ms in enumerate(baseline.milestones or []):
        _add(f"milestones[{i}].external_date", ms.external_date)

    # Dependencies & assumptions
    for i, dep in enumerate(baseline.dependencies_assumptions or []):
        _add(f"dependencies_assumptions[{i}].required_validation_date", dep.required_validation_date)
        _add(f"dependencies_assumptions[{i}].escalation_trigger", dep.escalation_trigger)

    # RAID items
    for i, item in enumerate(baseline.raid_items or []):
        _add(f"raid_items[{i}].due_date", item.due_date)

    # Decisions
    for i, dec in enumerate(baseline.decisions or []):
        _add(f"decisions[{i}].decision_date", dec.decision_date)

    # Talent onboarding
    if baseline.talent_onboarding is not None:
        _add("talent_onboarding.onboarding_completion_date", baseline.talent_onboarding.onboarding_completion_date)

    # Top-level SOW dates
    _add("sow_awarded_date", baseline.sow_awarded_date)
    _add("original_sow_start_date", baseline.original_sow_start_date)

    # SOW interpretation
    sow_int = baseline.sow_interpretation
    if sow_int is not None:
        _add("sow_interpretation.approval_expectations", sow_int.approval_expectations)
        for i, item in enumerate(sow_int.constraints or []):
            _add(f"sow_interpretation.constraints[{i}]", item)
        for i, item in enumerate(sow_int.assumptions or []):
            _add(f"sow_interpretation.assumptions[{i}]", item)
        for i, item in enumerate(sow_int.customer_obligations or []):
            _add(f"sow_interpretation.customer_obligations[{i}]", item)

    # Charter milestones summary
    if baseline.charter is not None:
        _add("charter.key_milestones_summary", baseline.charter.key_milestones_summary)

    return fields


def _build_finding(
    field_path: str,
    claim_type: str,
    claim_raw: str,
    outcome: str,
    sow_conflict_value: Optional[str],
    corpus_roles: Sequence[str],
) -> ValidationFinding:
    roles_label = ", ".join(corpus_roles) if corpus_roles else "none"
    if outcome == PROVENANCE_SUPPORTING_CONFLICTS_SOW:
        return ValidationFinding(
            invariant_id="BAS-12",
            severity="error",
            field_path=field_path,
            expected=sow_conflict_value,
            found=claim_raw,
            message=(
                f"[{PROVENANCE_SUPPORTING_CONFLICTS_SOW}] {field_path} {claim_type} '{claim_raw}' "
                f"matches a supporting document but conflicts with the primary SOW value "
                f"'{sow_conflict_value}' (corpus_roles=[{roles_label}]). Primary SOW takes precedence."
            ),
        )
    if outcome == PROVENANCE_GROUNDED_SUPPORTING:
        return ValidationFinding(
            invariant_id="BAS-12",
            severity="warning",
            field_path=field_path,
            found=claim_raw,
            message=(
                f"[{PROVENANCE_GROUNDED_SUPPORTING}] {field_path} {claim_type} '{claim_raw}' "
                f"matches only a supporting document; primary SOW is silent on this claim "
                f"(corpus_roles=[{roles_label}])."
            ),
        )
    return ValidationFinding(
        invariant_id="BAS-12",
        severity="warning",
        field_path=field_path,
        found=claim_raw,
        message=(
            f"[{PROVENANCE_UNGROUNDED}] {field_path} {claim_type} '{claim_raw}' "
            f"does not match any ingested source document (corpus_roles=[{roles_label}])."
        ),
    )


def audit_extraction_fidelity(
    baseline: StartupKitBaseline,
    documents: Sequence[ExtractedDocument],
    amount_tolerance_pct: float = DEFAULT_AMOUNT_TOLERANCE_PCT,
    field_paths: Optional[Set[str]] = None,
) -> List[ValidationFinding]:
    """Audit numeric and dated claims in ``baseline`` against ingested ``documents``.

    Returns an empty list when ``documents`` is empty. Emits a single ``corpus_incomplete`` warning
    when documents contain less than ``MIN_CORPUS_CHARS`` characters of extracted text (unless
    ``field_paths`` is provided for a targeted single-field re-audit).
    """
    if not documents:
        return []

    index = build_source_claim_index(documents)
    if index.total_chars < MIN_CORPUS_CHARS:
        if field_paths is not None:
            return []
        return [
            ValidationFinding(
                invariant_id="BAS-12",
                severity="warning",
                field_path="source_corpus",
                found=f"{index.total_chars} chars",
                message=(
                    f"[corpus_incomplete] Source corpus has only {index.total_chars} characters "
                    f"(below {MIN_CORPUS_CHARS}); skipping claim-level extraction-fidelity audit "
                    f"(corpus_roles=[{', '.join(index.corpus_roles) or 'none'}])."
                ),
            )
        ]

    findings: List[ValidationFinding] = []
    seen_keys: Set[Tuple[str, str, str, str]] = set()

    for field_path, text in _collect_audited_fields(baseline):
        if field_paths is not None and field_path not in field_paths:
            continue
        claims = extract_claims_from_text(text)

        for cur in claims.currency:
            outcome, conflict = _classify_currency(cur, index, amount_tolerance_pct, field_path)
            if outcome != PROVENANCE_GROUNDED_PRIMARY:
                key = (field_path, "currency", cur.raw, outcome)
                if key not in seen_keys:
                    seen_keys.add(key)
                    findings.append(
                        _build_finding(field_path, "currency", cur.raw, outcome, conflict, index.corpus_roles)
                    )

        for pct in claims.percentages:
            outcome, conflict = _classify_percent(pct, index, field_path)
            if outcome != PROVENANCE_GROUNDED_PRIMARY:
                key = (field_path, "percentage", pct.raw, outcome)
                if key not in seen_keys:
                    seen_keys.add(key)
                    findings.append(
                        _build_finding(field_path, "percentage", pct.raw, outcome, conflict, index.corpus_roles)
                    )

        for dur in claims.durations:
            outcome, conflict = _classify_duration(dur, index, field_path)
            if outcome != PROVENANCE_GROUNDED_PRIMARY:
                key = (field_path, "duration", dur.raw, outcome)
                if key not in seen_keys:
                    seen_keys.add(key)
                    findings.append(
                        _build_finding(field_path, "duration", dur.raw, outcome, conflict, index.corpus_roles)
                    )

        for dt in claims.dates:
            outcome, conflict = _classify_date(dt, index, field_path)
            if outcome != PROVENANCE_GROUNDED_PRIMARY:
                key = (field_path, "date", dt.raw, outcome)
                if key not in seen_keys:
                    seen_keys.add(key)
                    findings.append(
                        _build_finding(field_path, "date", dt.raw, outcome, conflict, index.corpus_roles)
                    )

    return findings


def format_fidelity_escalation_notes(findings: Sequence[ValidationFinding]) -> List[str]:
    """Format BAS-12 findings for Fact Review escalation banners."""
    notes: List[str] = []
    for f in findings:
        if f.invariant_id != "BAS-12":
            continue
        prefix = "ERROR (SOW conflict)" if f.severity == "error" else "WARNING (extraction fidelity)"
        notes.append(f"{prefix}: {f.message}")
    return notes
