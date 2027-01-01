"""Shared category-aware numeric and date fact extraction for Client and Governance Decks (DCK-04).

Replaces the flattened ``day_counts`` union with a typed ``DeckNumericFacts`` dataclass
whose day-count categories are kept strictly separate so validators never match a real
number from one category against a claim belonging to another (HTL-106 / DCK-04).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import re
from typing import Dict, List, Optional, Set, Tuple

from src.core.models import StartupKitBaseline

DAY_MENTION_RE = re.compile(
    r"\b(\d+)\s*(?:[-/]\s*)?(?:(?:business|calendar|working)\s*[-/]?\s*)?days?\b",
    re.IGNORECASE,
)

ATTEMPT_COUNT_RE = re.compile(
    r"\b(\d+)\s*(?:[-/]\s*)?(?:repeated\s+)?(?:remediation\s+|rework\s+)?attempts?\b",
    re.IGNORECASE,
)

NUMBER_WORD_TO_INT: Dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
}

INT_TO_NUMBER_WORD: Dict[int, str] = {v: k for k, v in NUMBER_WORD_TO_INT.items()}

_SPRINT_CADENCE_RE = re.compile(
    r"\b(?P<num>\d+|one|two|three|four|five|six|bi[-\s]?weekly)\s*[-\s]*weeks?\s+sprints?\b"
    r"|\b(?P<bi>bi[-\s]?weekly)\s+sprints?\b"
    r"|\b(?P<wk>weekly)\s+sprints?\b"
    r"|\bsprints?\s+(?:of|lasting|are)\s+(?P<num2>\d+|one|two|three|four|five|six)\s*[-\s]*weeks?\b",
    re.IGNORECASE,
)

_REWORK_CONTEXT_RE = re.compile(
    r"\b(?:defect|non-conformance|deficiency|remediation|rework|cure\s+period|rejection)\b",
    re.IGNORECASE,
)

_PREREQ_CONTEXT_RE = re.compile(
    r"\b(?:prerequisite|input|access|environment|lead\s+time|provision|onboarding|readiness|before\s+day\s+1)\b",
    re.IGNORECASE,
)

_WARRANTY_CONTEXT_RE = re.compile(
    r"\b(?:operational\s+stability|warranty|defect\s+watch|hypercare|cure\s+period)\b",
    re.IGNORECASE,
)

_DISPUTE_CONTEXT_RE = re.compile(
    r"\b(?:level\s+(?:one|two|three|1|2|3)|dispute\s+escalation|dispute\s+resolution|dispute\s+protocol|escalat(?:ion|e))\b",
    re.IGNORECASE,
)


def extract_day_mentions(text: str) -> List[int]:
    """Extract integer day counts mentioned in ``text``."""
    if not text:
        return []
    return [int(m.group(1)) for m in DAY_MENTION_RE.finditer(text)]


def _parse_iso_date(val: object) -> Optional[date]:
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        clean = val.strip()
        if not clean:
            return None
        try:
            return date.fromisoformat(clean[:10])
        except ValueError:
            return None
    return None


def _extract_sprint_cadence_weeks(text: str) -> Optional[int]:
    """Extract stated sprint length in weeks from baseline prose, or None if unstated."""
    if not text:
        return None
    m = _SPRINT_CADENCE_RE.search(text)
    if not m:
        return None
    if m.group("wk"):
        return 1
    if m.group("bi"):
        return 2
    raw = (m.group("num") or m.group("num2") or "").strip().lower()
    if not raw:
        return None
    if raw.startswith("bi"):
        return 2
    if raw.isdigit():
        return int(raw)
    return NUMBER_WORD_TO_INT.get(raw)


def format_sprint_cadence_phrase(weeks: Optional[int]) -> str:
    """Format a sprint cadence phrase such as 'two-week sprints'."""
    effective = weeks if weeks and weeks > 0 else 2
    word = INT_TO_NUMBER_WORD.get(effective, str(effective))
    return f"{word}-week sprints"


def format_sprint_cadence_title(weeks: Optional[int]) -> str:
    """Format the Programmatic Slide 8 header derived from sprint_cadence_weeks."""
    return f"Mobilize, deliver in {format_sprint_cadence_phrase(weeks)}, then close"


@dataclass
class DeckNumericFacts:
    """Strictly categorized numeric and date facts extracted from a StartupKitBaseline.

    Intentionally does NOT expose a flattened ``day_counts`` union to validators.
    """

    milestone_acceptance_period_days: Set[int] = field(default_factory=set)
    rework_remediation_days: Set[int] = field(default_factory=set)
    dispute_escalation_days: Set[int] = field(default_factory=set)
    operational_warranty_days: Set[int] = field(default_factory=set)
    prerequisite_lead_days: Set[int] = field(default_factory=set)
    attempt_counts: Set[int] = field(default_factory=set)
    risk_due_dates: Dict[str, date] = field(default_factory=dict)
    milestone_target_dates: Dict[str, date] = field(default_factory=dict)
    engagement_window_dates: Tuple[Optional[date], Optional[date]] = (None, None)
    sprint_cadence_weeks: Optional[int] = None

    def days_for_category(self, category: str) -> Optional[Set[int]]:
        """Return the strictly scoped day-count set for a known category, or None if ambiguous."""
        if category == "milestone_acceptance_period":
            return self.milestone_acceptance_period_days
        if category == "rework_remediation":
            return self.rework_remediation_days
        if category == "dispute_escalation":
            return self.dispute_escalation_days
        if category == "operational_warranty":
            return self.operational_warranty_days
        if category == "prerequisites_and_execution":
            return self.prerequisite_lead_days
        return None


def classify_day_claim_category(label: Optional[str], sentence: str) -> str:
    """Determine the numeric fact category for a step/sentence label and text.

    Returns one of:
      - 'milestone_acceptance_period'
      - 'dispute_escalation'
      - 'operational_warranty'
      - 'rework_remediation'
      - 'prerequisites_and_execution'
      - 'ambiguous'
    """
    clean_lbl = label.lower().strip(" :*#_-") if label else ""
    full_text = f"{clean_lbl} {sentence}".lower()

    # 1. Dispute / escalation checks
    if clean_lbl in {"exceptions", "escalation", "dispute", "dispute protocols", "dispute resolution"}:
        return "dispute_escalation"
    if re.search(
        r"\b(?:dispute\s+escalation|dispute\s+protocol|dispute\s+resolution|dispute|escalat(?:ion|e)|level\s+(?:one|two|three|1|2|3))\b",
        full_text,
    ):
        return "dispute_escalation"

    # 2. Operational warranty / hypercare checks
    if clean_lbl in {"warranty", "hypercare", "operational stability", "defect watch"}:
        return "operational_warranty"
    if re.search(r"\b(?:operational\s+stability|warranty|hypercare|defect\s+watch)\b", full_text):
        return "operational_warranty"

    # 3. Core Milestone Acceptance Period checks (Card 1 and Card 3 core acceptance mechanics)
    if clean_lbl in {
        "review", "client review", "review period", "review and slas", "acceptance period", "evaluation",
        "submission", "formal submission", "milestone submission", "decisions", "decision",
        "deemed accepted", "deemed acceptance", "passive acceptance", "passive sign-off",
        "sign-off", "sign-off and invoicing", "certification", "acceptance certification",
        "next gate", "billing gate", "invoicing",
    }:
        return "milestone_acceptance_period"

    if re.search(
        r"\b(?:milestone\s+acceptance\s+period|acceptance\s+(?:period|window|clock)|evaluate(?:,\s*review)?(?:\s+and\s+test)?|review\s+(?:window|period|deliverables)|days?\s+to\s+(?:review|evaluate|test|accept)|review\s+and\s+accept|deemed\s+accept|passive\s+accept|passive\s+sign-off|notice\s+of\s+(?:failure|completion)|decision\s+request)\b",
        full_text,
    ):
        return "milestone_acceptance_period"

    # 4. Defect triage / rework / remediation / cure
    if clean_lbl in {
        "triage", "defect triage", "non-conformance", "deficiency", "defect notice",
        "remediation", "remedy", "rework", "rework limit", "repeated attempts",
        "cure period", "cure", "rejection", "rejection path",
    }:
        return "rework_remediation"
    if _REWORK_CONTEXT_RE.search(full_text):
        return "rework_remediation"

    # 5. Technical prerequisites / inputs / execution steps
    if clean_lbl in {
        "inputs ready", "prerequisites", "prerequisite", "execution", "execution and tracking",
        "delivery", "milestone delivery", "deliverable-specific rules", "deliverable rules",
    }:
        return "prerequisites_and_execution"

    return "ambiguous"


def _split_sentences(text: str) -> List[str]:
    if not text:
        return []
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def extract_deck_numeric_facts(baseline: Optional[StartupKitBaseline]) -> DeckNumericFacts:
    """Extract strictly categorized numeric and date facts from a StartupKitBaseline."""
    facts = DeckNumericFacts()
    if not baseline:
        return facts

    # 1. Deliverables (review windows, rework paths)
    if baseline.deliverables:
        for d in baseline.deliverables:
            rw = d.review_window or ""
            for day_val in extract_day_mentions(rw):
                facts.milestone_acceptance_period_days.add(day_val)

            rp = d.rejection_rework_path or ""
            for m in ATTEMPT_COUNT_RE.finditer(rp):
                facts.attempt_counts.add(int(m.group(1)))
            for day_val in extract_day_mentions(rp):
                facts.rework_remediation_days.add(day_val)

    # 2. SOW Interpretation (approval expectations, constraints, ambiguity notes)
    if baseline.sow_interpretation:
        s = baseline.sow_interpretation
        appr = s.approval_expectations or ""

        # Milestone Acceptance Period patterns in approval expectations:
        for m in re.finditer(
            r"(?:milestone\s+acceptance\s+period|acceptance\s+period|review\s+(?:window|period)|acceptance\s+window)"
            r"\s*(?:is|of|for|=|:)?\s*(?:an?\s+)?(?:additional\s+)?(\d+)\s*(?:[-/]\s*)?(?:(?:business|calendar|working)\s*[-/]?\s*)?days?",
            appr,
            re.IGNORECASE,
        ):
            facts.milestone_acceptance_period_days.add(int(m.group(1)))
        for m in re.finditer(
            r"(\d+)\s*(?:[-/]\s*)?(?:(?:business|calendar|working)\s*[-/]?\s*)?days?"
            r"\s*(?:from\s+(?:the\s+date\s+of\s+)?notice|\(the\s+[\'\"“]Milestone\s+Acceptance\s+Period[\'\"”]\)|\s*to\s+(?:evaluate|review|test|accept)|of\s+Milestone)",
            appr,
            re.IGNORECASE,
        ):
            facts.milestone_acceptance_period_days.add(int(m.group(1)))
        for m in re.finditer(
            r"evaluate(?:,\s*review)?\s+and(?:/or)?\s+test\s+(?:the\s+work\s+output\s+)?(?:within\s+)?(\d+)\s*(?:[-/]\s*)?(?:(?:business|calendar|working)\s*[-/]?\s*)?days?",
            appr,
            re.IGNORECASE,
        ):
            facts.milestone_acceptance_period_days.add(int(m.group(1)))

        # Dispute escalation sub-steps in approval expectations:
        for m in re.finditer(
            r"(?:level\s+(?:one|two|three|1|2|3)|dispute\s+escalation|dispute\s+resolution|dispute\s+protocol).*?(\d+)\s*(?:business|calendar|working)?\s*days?",
            appr,
            re.IGNORECASE,
        ):
            facts.dispute_escalation_days.add(int(m.group(1)))

        # Rework attempt limits:
        for m in ATTEMPT_COUNT_RE.finditer(appr):
            facts.attempt_counts.add(int(m.group(1)))

        # Operational stability / warranty:
        for m in re.finditer(
            r"\b(\d+)\s*(?:[-/]\s*)?(?:(?:business|calendar|working)\s*[-/]?\s*)?days?\s*(?:operational\s+stability|warranty|defect\s+watch|hypercare|cure\s+period)\b",
            appr,
            re.IGNORECASE,
        ):
            facts.operational_warranty_days.add(int(m.group(1)))
        for m in re.finditer(
            r"(?:operational\s+stability|warranty|defect\s+watch|hypercare|cure\s+period).*?(\d+)\s*(?:[-/]\s*)?(?:(?:business|calendar|working)\s*[-/]?\s*)?days?\b",
            appr,
            re.IGNORECASE,
        ):
            facts.operational_warranty_days.add(int(m.group(1)))

        # Rework/remediation day counts strictly from rework-context sentences in approval_expectations & ambiguity_notes:
        for text in [appr, *(s.ambiguity_notes or [])]:
            for sent in _split_sentences(text):
                if _REWORK_CONTEXT_RE.search(sent) and not _WARRANTY_CONTEXT_RE.search(sent) and not _DISPUTE_CONTEXT_RE.search(sent):
                    for day_val in extract_day_mentions(sent):
                        if day_val not in facts.milestone_acceptance_period_days:
                            facts.rework_remediation_days.add(day_val)

        # Prerequisite lead days strictly from constraints:
        for constraint in (s.constraints or []):
            for sent in _split_sentences(constraint):
                if _WARRANTY_CONTEXT_RE.search(sent) or _DISPUTE_CONTEXT_RE.search(sent):
                    continue
                for day_val in extract_day_mentions(sent):
                    facts.prerequisite_lead_days.add(day_val)

    # 3. Dependencies & Assumptions (prerequisite lead days)
    if baseline.dependencies_assumptions:
        for da in baseline.dependencies_assumptions:
            desc = da.description or ""
            for sent in _split_sentences(desc):
                if _WARRANTY_CONTEXT_RE.search(sent) or _DISPUTE_CONTEXT_RE.search(sent):
                    continue
                if _PREREQ_CONTEXT_RE.search(sent) or (da.type or "").lower() == "dependency":
                    for day_val in extract_day_mentions(sent):
                        facts.prerequisite_lead_days.add(day_val)

    # 4. Contract Ambiguities
    if baseline.contract_ambiguities:
        for a in baseline.contract_ambiguities:
            combined_amb = f"{a.conflicting_clauses or ''} {a.recommended_clarification or ''}"
            for m in re.finditer(
                r"(?:level\s+(?:one|two|three|1|2|3)|dispute\s+escalation|dispute\s+resolution|dispute\s+protocol).*?(\d+)\s*(?:business|calendar|working)?\s*days?",
                combined_amb,
                re.IGNORECASE,
            ):
                facts.dispute_escalation_days.add(int(m.group(1)))
            for m in re.finditer(
                r"\b(\d+)\s*(?:[-/]\s*)?(?:(?:business|calendar|working)\s*[-/]?\s*)?days?\s*(?:operational\s+stability|warranty|defect\s+watch|hypercare)\b",
                combined_amb,
                re.IGNORECASE,
            ):
                facts.operational_warranty_days.add(int(m.group(1)))
            for m in ATTEMPT_COUNT_RE.finditer(combined_amb):
                facts.attempt_counts.add(int(m.group(1)))
            for sent in _split_sentences(combined_amb):
                if _REWORK_CONTEXT_RE.search(sent) and not _WARRANTY_CONTEXT_RE.search(sent) and not _DISPUTE_CONTEXT_RE.search(sent):
                    for day_val in extract_day_mentions(sent):
                        if day_val not in facts.milestone_acceptance_period_days:
                            facts.rework_remediation_days.add(day_val)

    # 5. Charter (operational warranty + sprint cadence)
    charter_text = ""
    if baseline.charter:
        c = baseline.charter
        charter_text = " ".join([
            *(c.exclusions or []),
            *(c.success_criteria or []),
            *(c.key_milestones_summary or []),
            *(c.delivery_objectives or []),
            *(c.high_level_scope or []),
            c.solution_overview or "",
            c.project_purpose or "",
        ])
        for m in re.finditer(
            r"\b(\d+)\s*(?:[-/]\s*)?(?:(?:business|calendar|working)\s*[-/]?\s*)?days?\s*(?:operational\s+stability|warranty|defect\s+watch|hypercare)\b",
            charter_text,
            re.IGNORECASE,
        ):
            facts.operational_warranty_days.add(int(m.group(1)))

    # 6. Risk due dates (keyed by risk.id)
    if baseline.raid_items:
        for r in baseline.raid_items:
            if r.id and r.due_date:
                parsed = _parse_iso_date(r.due_date)
                if parsed is not None:
                    facts.risk_due_dates[r.id] = parsed

    # 7. Milestone target dates (keyed by milestone.id)
    if baseline.milestones:
        for ms in baseline.milestones:
            if ms.id and ms.external_date:
                parsed = _parse_iso_date(ms.external_date)
                if parsed is not None:
                    facts.milestone_target_dates[ms.id] = parsed

    # 8. Engagement window dates
    start_dt = _parse_iso_date(baseline.sow_awarded_date) or _parse_iso_date(baseline.original_sow_start_date)
    end_dt = max(facts.milestone_target_dates.values()) if facts.milestone_target_dates else None
    facts.engagement_window_dates = (start_dt, end_dt)

    # 9. Sprint cadence weeks (stated in charter, SOW interpretation, or deliverables)
    cadence_corpus_parts = [charter_text]
    if baseline.sow_interpretation:
        cadence_corpus_parts.extend([
            baseline.sow_interpretation.approval_expectations or "",
            *(baseline.sow_interpretation.constraints or []),
            *(baseline.sow_interpretation.assumptions or []),
        ])
    if baseline.deliverables:
        for d in baseline.deliverables:
            cadence_corpus_parts.append(d.name or "")
            cadence_corpus_parts.append(d.description or "")
    facts.sprint_cadence_weeks = _extract_sprint_cadence_weeks(" ".join(cadence_corpus_parts))

    return facts


def validate_risk_target_dates(
    rendered_risks: List[Tuple[str, str]],
    facts: DeckNumericFacts,
) -> List[str]:
    """Validate rendered (risk_id, target_date_str) pairs against facts.risk_due_dates.

    Flags date drift or wrong-risk date reuse.
    """
    errors: List[str] = []
    date_to_risk_ids: Dict[str, List[str]] = {}
    for rid, dt in facts.risk_due_dates.items():
        date_to_risk_ids.setdefault(str(dt), []).append(rid)

    for risk_id, target_date_str in rendered_risks:
        if not risk_id:
            continue
        clean_target = (target_date_str or "").strip()
        expected_date = facts.risk_due_dates.get(risk_id)
        if expected_date is not None:
            expected_str = str(expected_date)
            if clean_target != expected_str:
                other_owners = [
                    rid for rid in date_to_risk_ids.get(clean_target, []) if rid != risk_id
                ]
                if other_owners:
                    errors.append(
                        f"DCK-04 risk target_date mismatch for {risk_id}: rendered '{clean_target}' "
                        f"belongs to {', '.join(other_owners)}, expected '{expected_str}'."
                    )
                else:
                    errors.append(
                        f"DCK-04 risk target_date drift for {risk_id}: rendered '{clean_target}', "
                        f"expected '{expected_str}'."
                    )
        elif clean_target and clean_target.upper() != "TBD":
            other_owners = date_to_risk_ids.get(clean_target, [])
            if other_owners:
                errors.append(
                    f"DCK-04 risk target_date reuse for {risk_id}: rendered '{clean_target}' "
                    f"belongs to {', '.join(other_owners)}, but {risk_id} has no extracted due_date."
                )
            else:
                errors.append(
                    f"DCK-04 ungrounded risk target_date for {risk_id}: rendered '{clean_target}', "
                    f"but {risk_id} has no extracted due_date."
                )
    return errors
