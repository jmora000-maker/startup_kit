"""Validation rules and self-critique checks for Scope Baseline document (HTL-108, BAS-01/02/03)."""

from pathlib import Path
import re
from typing import List, Optional, Sequence, Tuple
import docx

from src.core.models import StartupKitBaseline
from src.generators.scope_baseline.models import (
    ScopeBaselineDocument,
    ScopeBaselineCritiqueFinding,
    PracticalDecisionExample,
)
from src.generators.scope_baseline.templates import _is_duplicate_exclusion

REQUIRED_TABLE1_DIMENSIONS = [
    "Engagement Objective & Purpose",
    "Application Scope & Boundary",
    "Authorized Deliverables & Work Streams",
    "Delivery Model & Service Boundaries",
    "Operating Assumptions & Dependencies",
    "Commercial Controls & Governance",
]

REQUIRED_CLASSIFICATIONS = {"Clarification", "Reprioritization", "Expansion", "Dependency Impact"}

REQUIRED_TABLE3_DIMENSIONS = [
    "Deliverable Boundary",
    "Domain & Application Scope",
    "Service Depth & Delivery Boundaries",
    "Effort Burn & NTE Ceilings",
    "Core Dependency Health",
]

# Commercial term safeguards
BANNED_FIXED_BID_TERMS = [
    r"\bNTE\b",
    r"\bnot-to-exceed\b",
    r"\bhourly burn\b",
    r"\btimesheet(?:s)? billing\b",
    r"\bweekly burn rate\b",
]

BANNED_TM_TERMS = [
    r"\bfixed[- ]price milestone\b",
    r"\bfixed fee milestone\b",
    r"\bfixed contract fee\b",
]

PLACEHOLDER_PATTERNS = [
    r"\bTODO\b",
    r"\bTBD\b",
    r"\bFIXME\b",
    r"\[CONFIRMATION\s+REQUIRED\]",
    r"\[insert\b[^\]]*\]",
    r"<placeholder>",
    r"\bSystem\s+[XYZ]\b",
    r"\bFeature\s+[XYZ]\b",
    r"\blorem ipsum\b",
]

REQUIRED_DOCX_HEADINGS = [
    "1. Scope Baseline Summary",
    "2. Change Decision Matrix",
    "3. Decision Rules & Commercial Controls",
    "4. Scope Classification Guide",
    "5. Practical Example Decisions",
]

# Shared sentinel emitted by builder._format_context_summary when a grounding field is empty.
NONE_SPECIFIED_SENTINEL = "None specified"

# Negative list of generic boilerplate phrases flagged in Table 5 scenario_description
# ONLY when the baseline contains populated grounding facts (BAS-08).
GENERIC_TABLE5_PHRASE_PATTERNS: List[Tuple[str, str]] = [
    (r"\breorder(?:ing)?\s+columns?\b", "reorder columns"),
    (r"\bthe\s+baseline\s+does\s+not\s+list\s+deliverables\b", "the baseline does not list deliverables"),
    (r"\badditional\s+environment\s+that\s+was\s+never\s+part\s+of\b", "additional environment that was never part of"),
]

_UNNAMED_AUTHORIZED_DELIVERABLE_PATTERN = re.compile(
    r"\ban\s+already[- ]authorized\s+(?:milestone\s+)?deliverable\b",
    re.IGNORECASE,
)

_GROUNDING_STOPWORDS = frozenset({
    "about", "above", "across", "after", "again", "against", "along", "among",
    "around", "baseline", "based", "because", "before", "being", "below",
    "between", "both", "client", "confirmation", "contract", "contracted",
    "could", "customer", "deliverable", "deliverables", "delivery", "dependencies",
    "dependency", "during", "each", "environment", "excluded", "exclusion",
    "exclusions", "from", "have", "having", "into", "item", "items", "list",
    "milestone", "milestones", "more", "most", "must", "none", "only", "other",
    "outside", "over", "package", "phase", "plan", "project", "provided",
    "providing", "required", "requirements", "review", "scope", "service",
    "services", "should", "some", "specified", "standard", "stated", "support",
    "system", "systems", "team", "than", "that", "their", "them", "then", "there",
    "these", "they", "this", "those", "through", "time", "under", "until", "upon",
    "using", "very", "what", "when", "where", "which", "while", "will", "with",
    "within", "without", "work", "would",
})


def _normalize_text(text: str) -> str:
    """Normalize line endings and trim outer whitespace for deterministic comparison."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _check_non_empty_and_placeholders(
    text: str,
    *,
    label: str,
    target: str,
    retryable: bool,
    field_path: Optional[str] = None,
) -> List[ScopeBaselineCritiqueFinding]:
    """Check a single field for empty text or unreplaced placeholder tokens."""
    findings: List[ScopeBaselineCritiqueFinding] = []
    if not text or not text.strip():
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="PLACEHOLDER",
                target=target,
                retryable=retryable,
                field_path=field_path,
                message=f"{label} is empty or whitespace-only.",
            )
        )
        return findings

    for pat in PLACEHOLDER_PATTERNS:
        if re.search(pat, text, re.IGNORECASE):
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="PLACEHOLDER",
                    target=target,
                    retryable=retryable,
                    field_path=field_path,
                    message=f"{label} contains placeholder text matching '{pat}'.",
                )
            )
    return findings


def _check_commercial_terms(
    text: str,
    variant: str,
    *,
    label: str,
    target: str,
    retryable: bool,
    field_path: Optional[str] = None,
) -> List[ScopeBaselineCritiqueFinding]:
    """Variant-aware reuse of BANNED_FIXED_BID_TERMS and BANNED_TM_TERMS."""
    findings: List[ScopeBaselineCritiqueFinding] = []
    if variant == "Fixed Bid":
        for pat in BANNED_FIXED_BID_TERMS:
            if re.search(pat, text, re.IGNORECASE):
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="COMMERCIAL-TERM",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"Fixed Bid {label} mentions forbidden T&M term matching '{pat}'.",
                    )
                )
    elif variant in ("Time and Materials", "Programmatic"):
        for pat in BANNED_TM_TERMS:
            if re.search(pat, text, re.IGNORECASE):
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="COMMERCIAL-TERM",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{variant} {label} mentions forbidden Fixed Bid term matching '{pat}'.",
                    )
                )
    return findings


def _check_htl_114_role_attribution(
    classification: str,
    text: str,
    variant: str,
    *,
    label: str,
    target: str,
    retryable: bool,
    field_path: Optional[str] = None,
) -> List[ScopeBaselineCritiqueFinding]:
    """Verify HTL-114 role attribution for a row/example matching its contract variant."""
    findings: List[ScopeBaselineCritiqueFinding] = []
    lower = (text or "").lower()
    is_prog = variant == "Programmatic"

    if classification == "Clarification":
        if is_prog:
            if "product manager" not in lower or "leads" not in lower:
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} must state that Product Manager leads Clarification under Programmatic.",
                    )
                )
            if "talent pm leads" in lower:
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} assigns 'Talent PM leads' under Programmatic (expected Product Manager).",
                    )
                )
        else:
            if "talent pm" not in lower or "leads" not in lower:
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} must state that Talent PM leads Clarification under {variant}.",
                    )
                )
            if "product manager leads" in lower:
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} assigns 'Product Manager leads' under {variant} (expected Talent PM).",
                    )
                )
            if re.search(r"\b(?:delivery manager|dm|pmo lead)\s+(?:leads|approves)\b|\bapproved by\s+(?:delivery manager|dm|pmo lead)\b", lower):
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} misattributes Clarification lead/approval authority to DM/PMO Lead instead of Talent PM.",
                    )
                )

    elif classification == "Reprioritization":
        if is_prog:
            has_client_po = "client po" in lower or "client product owner" in lower
            has_pm = "product manager" in lower
            if not (has_client_po and has_pm):
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} must state Client PO/Client Product Owner decides and Product Manager confirms/facilitates capacity under Programmatic.",
                    )
                )
            if "talent pm leads" in lower:
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} assigns 'Talent PM leads' under Programmatic (expected Client PO + Product Manager).",
                    )
                )
        else:
            if "talent pm" not in lower or "leads" not in lower:
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} must state that Talent PM leads Reprioritization under {variant}.",
                    )
                )
            if "product manager leads" in lower:
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} assigns 'Product Manager leads' under {variant} (expected Talent PM).",
                    )
                )
            if re.search(r"\b(?:delivery manager|dm|pmo lead)\s+(?:leads|approves)\b|\bapproved by\s+(?:delivery manager|dm|pmo lead)\b", lower):
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target=target,
                        retryable=retryable,
                        field_path=field_path,
                        message=f"{label} misattributes Reprioritization lead/approval authority to DM/PMO Lead instead of Talent PM.",
                    )
                )

    elif classification in ("Expansion", "Dependency Impact"):
        expected_trigger = "product manager" if is_prog else "talent pm"
        wrong_trigger_role = "talent pm" if is_prog else "product manager"
        trigger_verb_pattern = r"\b(?:triggers?|identifies|identified|flags?|flagged|escalates?|escalated)\b"
        has_dm = "delivery manager" in lower or re.search(r"\bdm\b", lower) is not None
        has_pmo = "pmo lead" in lower
        has_expected_trigger = expected_trigger in lower and re.search(trigger_verb_pattern, lower) is not None
        if not has_expected_trigger:
            expected_label = "Product Manager" if is_prog else "Talent PM"
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="HTL-114",
                    target=target,
                    retryable=retryable,
                    field_path=field_path,
                    message=f"{label} must state that {expected_label} triggers/identifies {classification} under {variant}.",
                )
            )
        if not (has_dm and has_pmo):
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="HTL-114",
                    target=target,
                    retryable=retryable,
                    field_path=field_path,
                    message=f"{label} must route {classification} to Delivery Manager (DM) and PMO Lead.",
                )
            )
        wrong_match = re.search(rf"\b{re.escape(wrong_trigger_role)}\s+{trigger_verb_pattern}", lower)
        if wrong_match:
            expected_label = "Product Manager" if is_prog else "Talent PM"
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="HTL-114",
                    target=target,
                    retryable=retryable,
                    field_path=field_path,
                    message=f"{label} uses '{wrong_match.group(0)}' under {variant} (expected {expected_label}).",
                )
            )

    return findings


def _check_table1_fact_grounding(
    doc: ScopeBaselineDocument,
    baseline: StartupKitBaseline,
) -> List[ScopeBaselineCritiqueFinding]:
    """BAS-01: Verify every approved deliverable, exclusion, dependency, and obligation appears in Table 1."""
    findings: List[ScopeBaselineCritiqueFinding] = []
    t1_map = {r.dimension: r for r in doc.table1_summary}
    charter = baseline.charter
    sow_int = baseline.sow_interpretation

    # 1. Deliverables grounding -> Table 1 Row 3
    r3 = t1_map.get("Authorized Deliverables & Work Streams")
    if r3 is not None:
        r3_text = r3.authorized_work.lower()
        if baseline.deliverables:
            for d in baseline.deliverables:
                d_id = (d.id or "").strip()
                d_name = (d.name or "").strip()
                if not d_id and not d_name:
                    continue
                if d_name.startswith("[CONFIRMATION"):
                    continue
                if (d_id and d_id.lower() in r3_text) or (d_name and d_name.lower() in r3_text):
                    continue
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="BAS-01",
                        target="table1",
                        retryable=False,
                        field_path="table1_summary[Authorized Deliverables & Work Streams].authorized_work",
                        message=f"Approved deliverable '{d_id}: {d_name}' is missing from Table 1.",
                    )
                )
        elif charter and charter.key_deliverables_summary:
            for item in charter.key_deliverables_summary:
                clean = str(item).strip()
                if not clean or clean.startswith("[CONFIRMATION"):
                    continue
                if clean.lower() not in r3_text:
                    findings.append(
                        ScopeBaselineCritiqueFinding(
                            check_id="BAS-01",
                            target="table1",
                            retryable=False,
                            field_path="table1_summary[Authorized Deliverables & Work Streams].authorized_work",
                            message=f"Approved deliverable summary '{clean}' is missing from Table 1.",
                        )
                    )

    # 2. Exclusions grounding -> Table 1 Row 1 excluded_scope (respecting HTL-122 deduplication)
    r1 = t1_map.get("Engagement Objective & Purpose")
    if r1 is not None:
        raw_exclusions: List[str] = []
        if charter and charter.exclusions:
            raw_exclusions.extend(charter.exclusions)
        if sow_int and sow_int.out_of_scope_items:
            raw_exclusions.extend(sow_int.out_of_scope_items)

        rendered_excl_items = [
            line.lstrip("•").strip()
            for line in (r1.excluded_scope or "").splitlines()
            if line.strip()
        ]
        rendered_excl_lower = r1.excluded_scope.lower()

        for item in raw_exclusions:
            cleaned = str(item).strip().rstrip(".")
            if not cleaned or cleaned.startswith("[CONFIRMATION"):
                continue
            if cleaned.lower() in rendered_excl_lower:
                continue
            if _is_duplicate_exclusion(cleaned, rendered_excl_items, threshold=0.55):
                continue
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="BAS-01",
                    target="table1",
                    retryable=False,
                    field_path="table1_summary[Engagement Objective & Purpose].excluded_scope",
                    message=f"Approved exclusion '{cleaned}' is missing from Table 1 excluded_scope.",
                )
            )

    # 3. Dependencies & customer obligations grounding -> Table 1 Row 5
    r5 = t1_map.get("Operating Assumptions & Dependencies")
    if r5 is not None:
        r5_text = r5.authorized_work.lower()
        if baseline.dependencies_assumptions:
            for item in baseline.dependencies_assumptions:
                dep_id = (item.id or "").strip()
                dep_desc = (item.description or "").strip()
                if not dep_id and not dep_desc:
                    continue
                if dep_desc.startswith("[CONFIRMATION"):
                    continue
                if (dep_id and dep_id.lower() in r5_text) or (dep_desc and dep_desc.lower() in r5_text):
                    continue
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="BAS-01",
                        target="table1",
                        retryable=False,
                        field_path="table1_summary[Operating Assumptions & Dependencies].authorized_work",
                        message=f"Approved dependency/assumption '{dep_id}: {dep_desc}' is missing from Table 1.",
                    )
                )
        elif sow_int and sow_int.dependencies:
            for dep in sow_int.dependencies:
                clean = str(dep).strip()
                if not clean or clean.startswith("[CONFIRMATION"):
                    continue
                if clean.lower() not in r5_text:
                    findings.append(
                        ScopeBaselineCritiqueFinding(
                            check_id="BAS-01",
                            target="table1",
                            retryable=False,
                            field_path="table1_summary[Operating Assumptions & Dependencies].authorized_work",
                            message=f"Approved dependency '{clean}' is missing from Table 1.",
                        )
                    )

        if sow_int and sow_int.customer_obligations:
            for cob in sow_int.customer_obligations:
                clean = str(cob).strip()
                if not clean or clean.startswith("[CONFIRMATION"):
                    continue
                if clean.lower() not in r5_text:
                    findings.append(
                        ScopeBaselineCritiqueFinding(
                            check_id="BAS-01",
                            target="table1",
                            retryable=False,
                            field_path="table1_summary[Operating Assumptions & Dependencies].authorized_work",
                            message=f"Approved customer obligation '{clean}' is missing from Table 1.",
                        )
                    )

    return findings


def _check_cross_table_table5_grounding(
    examples: Sequence[PracticalDecisionExample],
    doc: ScopeBaselineDocument,
) -> List[ScopeBaselineCritiqueFinding]:
    """Cross-table grounding checks attributable to Table 5's LLM output (retryable=True)."""
    findings: List[ScopeBaselineCritiqueFinding] = []
    t1_map = {r.dimension: r for r in doc.table1_summary}
    t3_map = {r.control_dimension: r for r in doc.table3_decision_rules}

    # 1. Table 1 vs. Table 5 scope/exclusion contradictions
    r1 = t1_map.get("Engagement Objective & Purpose")
    excl_items: List[str] = []
    if r1 is not None:
        for line in (r1.excluded_scope or "").splitlines():
            cleaned = line.lstrip("•").strip().rstrip(".")
            if len(cleaned) >= 8 and not cleaned.lower().startswith("any strategic initiatives"):
                excl_items.append(cleaned)

    for ex in examples:
        ex_text = f"{ex.scenario_description} {ex.analysis} {ex.resolution_and_governance}"
        ex_lower = ex_text.lower()
        if ex.classification in ("Clarification", "Reprioritization"):
            for excl in excl_items:
                if excl.lower() in ex_lower:
                    findings.append(
                        ScopeBaselineCritiqueFinding(
                            check_id="CROSS-TABLE",
                            target="cross_table",
                            retryable=True,
                            field_path=f"table5_examples[{ex.classification}]",
                            message=(
                                f"Table 5 '{ex.classification}' example treats Table 1 excluded item "
                                f"'{excl}' as in-envelope instead of classifying it as Expansion."
                            ),
                        )
                    )

    # 2. Table 3 vs. Table 5 ready-backlog sprint threshold (Programmatic)
    if doc.contract_variant == "Programmatic":
        dep_rule = t3_map.get("Core Dependency Health")
        if dep_rule and re.search(r"\b2\s+sprints\b", dep_rule.governing_rule, re.IGNORECASE):
            for ex in examples:
                ex_text = f"{ex.scenario_description} {ex.analysis} {ex.resolution_and_governance}"
                for m in re.finditer(r"(\d+)\s+sprints?\s+of\s+(?:definition-of-ready|ready)\s+backlog", ex_text, re.IGNORECASE):
                    if m.group(1) != "2":
                        findings.append(
                            ScopeBaselineCritiqueFinding(
                                check_id="CROSS-TABLE",
                                target="cross_table",
                                retryable=True,
                                field_path=f"table5_examples[{ex.classification}]",
                                message=(
                                    f"Table 5 '{ex.classification}' example states '{m.group(0)}', "
                                    f"contradicting Table 3's '>= 2 sprints' ready backlog threshold."
                                ),
                            )
                        )

    # 3. Table 1 / Table 3 vs. Table 5 percentage trigger threshold
    r6 = t1_map.get("Commercial Controls & Governance")
    expected_pcts: List[str] = []
    if r6 is not None:
        for m in re.finditer(r"(?:variance|burn(?:\s+rate)?)\s*(?:>|exceeds|exceeding)?\s*(\d+)\s*%", r6.authorized_work, re.IGNORECASE):
            expected_pcts.append(m.group(1))
    if expected_pcts:
        expected_set = set(expected_pcts)
        for ex in examples:
            ex_text = f"{ex.scenario_description} {ex.analysis} {ex.resolution_and_governance}"
            for m in re.finditer(r"(?:variance|burn(?:\s+rate)?)\s*(?:>|exceeds|exceeding)?\s*(\d+)\s*%", ex_text, re.IGNORECASE):
                if m.group(1) not in expected_set:
                    findings.append(
                        ScopeBaselineCritiqueFinding(
                            check_id="CROSS-TABLE",
                            target="cross_table",
                            retryable=True,
                            field_path=f"table5_examples[{ex.classification}]",
                            message=(
                                f"Table 5 '{ex.classification}' example cites threshold '{m.group(0)}', "
                                f"contradicting Table 1 threshold(s) ({', '.join(f'{p}%' for p in sorted(expected_set))})."
                            ),
                        )
                    )

    return findings


def _clean_grounding_items(items: Sequence[object]) -> List[str]:
    """Filter empty, sentinel, and [CONFIRMATION...] strings (mirrors builder._format_context_summary)."""
    result: List[str] = []
    for x in items:
        s = str(x).strip()
        if not s or s == NONE_SPECIFIED_SENTINEL or s.startswith("[CONFIRMATION"):
            continue
        result.append(s)
    return result


def has_populated_table5_grounding(baseline: StartupKitBaseline) -> bool:
    """Return True if at least one of the 5 core Table 5 grounding fields is non-sentinel.

    Mirrors the 5 fields formatted in builder.py:
    high_level_scope, platform_commitments, deliverables_summary, exclusions_summary,
    and dependencies_summary. When all 5 evaluate to NONE_SPECIFIED_SENTINEL, Table 5
    grounding checks are skipped completely.
    """
    charter = baseline.charter
    sow_int = baseline.sow_interpretation

    high_level_scope = _clean_grounding_items(charter.high_level_scope if charter else [])
    platform_commitments = _clean_grounding_items(
        sow_int.platform_environment_commitments if sow_int else []
    )
    if baseline.deliverables:
        deliv_items = _clean_grounding_items(
            [f"{d.id}: {d.name}" for d in baseline.deliverables if (d.id or d.name)]
        )
    else:
        deliv_items = _clean_grounding_items(charter.key_deliverables_summary if charter else [])
    excl_items = _clean_grounding_items(
        (charter.exclusions if charter else []) + (sow_int.out_of_scope_items if sow_int else [])
    )
    if baseline.dependencies_assumptions:
        dep_items = _clean_grounding_items(
            [f"{d.id}: {d.description}" for d in baseline.dependencies_assumptions if (d.id or d.description)]
        )
    else:
        dep_items = _clean_grounding_items(sow_int.dependencies if sow_int else [])

    return bool(high_level_scope or platform_commitments or deliv_items or excl_items or dep_items)


def _extract_grounding_entities(
    baseline: StartupKitBaseline,
) -> List[Tuple[str, List[str], List[str], List[str]]]:
    """Extract matchable project entities from the 5 Table 5 grounding fields.

    Returns tuples of (canonical_label, ids, exact_phrases, distinctive_acronyms).
    """
    entities: List[Tuple[str, List[str], List[str], List[str]]] = []
    charter = baseline.charter
    sow_int = baseline.sow_interpretation

    def _add(canonical: str, ids: List[str], phrases: List[str]) -> None:
        clean_canon = canonical.strip()
        if not clean_canon or clean_canon.startswith("[CONFIRMATION") or clean_canon == NONE_SPECIFIED_SENTINEL:
            return
        clean_ids = [i.strip() for i in ids if i and i.strip() and not i.strip().startswith("[CONFIRMATION")]
        clean_phrases = [p.strip() for p in phrases if p and len(p.strip()) >= 4 and not p.strip().startswith("[CONFIRMATION")]
        acronyms: List[str] = []
        for p in clean_phrases:
            for acr in re.findall(r"\b[A-Z][A-Z0-9]{2,}\b", p):
                if acr not in acronyms and acr not in ("THE", "AND", "FOR", "NOT", "TBD", "NTE", "SOW", "PMO", "PDF", "CSV"):
                    acronyms.append(acr)
        if clean_ids or clean_phrases:
            entities.append((clean_canon, clean_ids, clean_phrases, acronyms))

    if baseline.deliverables:
        for d in baseline.deliverables:
            label = d.id or d.name
            if not label:
                continue
            phrases = [p for p in (d.name,) if p]
            ids = [d.id] if d.id else []
            _add(label, ids, phrases)
    elif charter and charter.key_deliverables_summary:
        for item in _clean_grounding_items(charter.key_deliverables_summary):
            m = re.match(r"^([A-Z]{2,5}-\d+)\s*:\s*(.+)$", item)
            if m:
                _add(m.group(1), [m.group(1)], [m.group(2)])
            else:
                _add(item, [], [item])

    if baseline.dependencies_assumptions:
        for dep in baseline.dependencies_assumptions:
            label = dep.id or dep.description
            if not label:
                continue
            ids = [dep.id] if dep.id else []
            phrases = [dep.description] if dep.description else []
            _add(label, ids, phrases)
    elif sow_int and sow_int.dependencies:
        for dep in _clean_grounding_items(sow_int.dependencies):
            _add(dep, [], [dep])

    if sow_int and sow_int.platform_environment_commitments:
        for plat in _clean_grounding_items(sow_int.platform_environment_commitments):
            _add(plat, [], [plat])

    if charter and charter.high_level_scope:
        for item in _clean_grounding_items(charter.high_level_scope):
            _add(item, [], [item])

    for excl in _clean_grounding_items(
        (charter.exclusions if charter else []) + (sow_int.out_of_scope_items if sow_int else [])
    ):
        _add(excl, [], [excl])

    return entities


def _match_entities_in_text(
    text: str,
    entities: Sequence[Tuple[str, List[str], List[str], List[str]]],
) -> List[str]:
    """Return canonical labels of baseline entities matched in text."""
    if not text:
        return []
    text_lower = text.lower()
    matched: List[str] = []
    seen = set()

    for canonical, ids, phrases, acronyms in entities:
        is_hit = False
        for ent_id in ids:
            if re.search(rf"\b{re.escape(ent_id)}\b", text, re.IGNORECASE):
                is_hit = True
                break
        if not is_hit:
            for phrase in phrases:
                if phrase.lower() in text_lower:
                    is_hit = True
                    break
        if not is_hit:
            for acr in acronyms:
                if re.search(rf"\b{re.escape(acr)}\b", text):
                    is_hit = True
                    break
        if not is_hit:
            text_tokens = set(re.findall(r"\b[a-z0-9]{4,}\b", text_lower)) - _GROUNDING_STOPWORDS
            for phrase in phrases:
                p_tokens = set(re.findall(r"\b[a-z0-9]{4,}\b", phrase.lower())) - _GROUNDING_STOPWORDS
                if len(p_tokens) >= 2 and len(text_tokens & p_tokens) >= 2:
                    is_hit = True
                    break
        if is_hit and canonical not in seen:
            seen.add(canonical)
            matched.append(canonical)

    return matched


def critique_table5_grounding(
    examples: Sequence[PracticalDecisionExample],
    baseline: StartupKitBaseline,
) -> List[ScopeBaselineCritiqueFinding]:
    """BAS-08: Verify Table 5 scenarios are grounded in distinct project entities (retryable=True).

    Skipped entirely when all 5 core grounding fields are empty / 'None specified'.
    """
    if not has_populated_table5_grounding(baseline):
        return []

    entities = _extract_grounding_entities(baseline)
    if not entities:
        return []

    findings: List[ScopeBaselineCritiqueFinding] = []
    all_distinct_entities: set = set()
    available_labels = [e[0] for e in entities[:8]]
    sample_hint = ", ".join(available_labels)

    for idx, ex in enumerate(examples):
        desc = ex.scenario_description or ""
        matched = _match_entities_in_text(desc, entities)
        all_distinct_entities.update(matched)
        field_path = f"table5_examples[{idx}:{ex.classification}].scenario_description"

        if not matched:
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="BAS-08",
                    target="table5",
                    retryable=True,
                    field_path=field_path,
                    message=(
                        f"Table 5 '{ex.classification}' scenario_description does not cite any concrete "
                        f"project entity from the baseline (e.g., {sample_hint})."
                    ),
                )
            )
            if _UNNAMED_AUTHORIZED_DELIVERABLE_PATTERN.search(desc):
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="BAS-08",
                        target="table5",
                        retryable=True,
                        field_path=field_path,
                        message=(
                            f"Table 5 '{ex.classification}' scenario_description uses generic phrase "
                            f"'an already-authorized deliverable' without naming a specific project deliverable."
                        ),
                    )
                )

        for pat, label in GENERIC_TABLE5_PHRASE_PATTERNS:
            if re.search(pat, desc, re.IGNORECASE):
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="BAS-08",
                        target="table5",
                        retryable=True,
                        field_path=field_path,
                        message=(
                            f"Table 5 '{ex.classification}' scenario_description contains generic "
                            f"boilerplate phrasing ('{label}') despite populated baseline grounding facts."
                        ),
                    )
                )

    unique_available = {e[0] for e in entities}
    if len(examples) >= 2 and len(unique_available) >= 2 and len(all_distinct_entities) < 2:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="BAS-08",
                target="table5",
                retryable=True,
                field_path="table5_examples",
                message=(
                    f"Table 5 scenarios collectively reference fewer than 2 distinct project entities "
                    f"(found {sorted(all_distinct_entities) or ['none']}). Distribute scenarios across "
                    f"at least 2-3 distinct deliverables, dependencies, exclusions, or platforms "
                    f"(e.g., {sample_hint})."
                ),
            )
        )

    return findings


def critique_table5_examples(
    examples: List[PracticalDecisionExample],
    variant: str,
    doc_model: Optional[ScopeBaselineDocument] = None,
    baseline: Optional[StartupKitBaseline] = None,
) -> List[ScopeBaselineCritiqueFinding]:
    """Run all retryable self-critique checks against Table 5 LLM examples."""
    findings: List[ScopeBaselineCritiqueFinding] = []

    # Reuse existing structural + banned-term validator directly
    for msg in validate_table5_examples(examples, variant):
        check_id = "COMMERCIAL-TERM" if "forbidden" in msg.lower() else "BAS-02"
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id=check_id,
                target="table5",
                retryable=True,
                field_path="table5_examples",
                message=msg,
            )
        )

    for idx, ex in enumerate(examples):
        prefix = f"table5_examples[{idx}:{ex.classification}]"
        for field_name, val in (
            ("scenario_description", ex.scenario_description),
            ("analysis", ex.analysis),
            ("resolution_and_governance", ex.resolution_and_governance),
        ):
            findings.extend(
                _check_non_empty_and_placeholders(
                    val,
                    label=f"Table 5 '{ex.classification}' {field_name}",
                    target="table5",
                    retryable=True,
                    field_path=f"{prefix}.{field_name}",
                )
            )
        findings.extend(
            _check_htl_114_role_attribution(
                ex.classification,
                ex.resolution_and_governance,
                variant,
                label=f"Table 5 '{ex.classification}' resolution_and_governance",
                target="table5",
                retryable=True,
                field_path=f"{prefix}.resolution_and_governance",
            )
        )

    if doc_model is not None:
        findings.extend(_check_cross_table_table5_grounding(examples, doc_model))

    if baseline is not None:
        findings.extend(critique_table5_grounding(examples, baseline))

    return findings


def critique_deterministic_tables(
    doc: ScopeBaselineDocument,
    baseline: Optional[StartupKitBaseline] = None,
) -> List[ScopeBaselineCritiqueFinding]:
    """Run non-retryable self-critique checks against Tables 1-4 (always block + human fix)."""
    findings: List[ScopeBaselineCritiqueFinding] = []
    variant = doc.contract_variant

    # 1. Table 1 structural checks (non-retryable)
    if len(doc.table1_summary) != 6:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="BAS-02",
                target="table1",
                retryable=False,
                field_path="table1_summary",
                message=f"Table 1 must have 6 rows, found {len(doc.table1_summary)}.",
            )
        )
    t1_dims = [r.dimension for r in doc.table1_summary]
    for req_dim in REQUIRED_TABLE1_DIMENSIONS:
        if req_dim not in t1_dims:
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="BAS-02",
                    target="table1",
                    retryable=False,
                    field_path="table1_summary",
                    message=f"Table 1 missing required dimension '{req_dim}'.",
                )
            )
    for idx, r in enumerate(doc.table1_summary):
        for field_name, val in (
            ("dimension", r.dimension),
            ("authorized_work", r.authorized_work),
            ("excluded_scope", r.excluded_scope),
        ):
            findings.extend(
                _check_non_empty_and_placeholders(
                    val,
                    label=f"Table 1 row '{r.dimension}' {field_name}",
                    target="table1",
                    retryable=False,
                    field_path=f"table1_summary[{idx}].{field_name}",
                )
            )
        body_text = f"{r.authorized_work} {r.excluded_scope}"
        findings.extend(
            _check_commercial_terms(
                body_text,
                variant,
                label=f"Table 1 row '{r.dimension}'",
                target="table1",
                retryable=False,
                field_path=f"table1_summary[{idx}]",
            )
        )

    # 2. Table 2 structural + HTL-114 + commercial checks (non-retryable)
    if len(doc.table2_change_matrix) != 4:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="BAS-02",
                target="table2",
                retryable=False,
                field_path="table2_change_matrix",
                message=f"Table 2 must have 4 rows, found {len(doc.table2_change_matrix)}.",
            )
        )
    t2_classes = set(r.classification for r in doc.table2_change_matrix)
    if t2_classes != REQUIRED_CLASSIFICATIONS:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="BAS-02",
                target="table2",
                retryable=False,
                field_path="table2_change_matrix",
                message=f"Table 2 classifications mismatch: {t2_classes} vs {REQUIRED_CLASSIFICATIONS}.",
            )
        )
    for idx, r in enumerate(doc.table2_change_matrix):
        for field_name, val in (
            ("trigger_condition", r.trigger_condition),
            ("governance_action", r.governance_action),
            ("commercial_impact", r.commercial_impact),
        ):
            findings.extend(
                _check_non_empty_and_placeholders(
                    val,
                    label=f"Table 2 '{r.classification}' {field_name}",
                    target="table2",
                    retryable=False,
                    field_path=f"table2_change_matrix[{idx}].{field_name}",
                )
            )
        findings.extend(
            _check_commercial_terms(
                f"{r.trigger_condition} {r.governance_action} {r.commercial_impact}",
                variant,
                label=f"Table 2 '{r.classification}'",
                target="table2",
                retryable=False,
                field_path=f"table2_change_matrix[{idx}]",
            )
        )
        findings.extend(
            _check_htl_114_role_attribution(
                r.classification,
                r.governance_action,
                variant,
                label=f"Table 2 '{r.classification}' governance_action",
                target="table2",
                retryable=False,
                field_path=f"table2_change_matrix[{idx}].governance_action",
            )
        )

    # 3. Table 3 structural + HTL-114 + variant-aware commercial checks (non-retryable)
    # NOTE: Skip control_dimension label ("Effort Burn & NTE Ceilings" is a fixed required
    # header across all variants) and skip BANNED_FIXED_BID_TERMS on Programmatic Table 3
    # where "not-to-exceed operational ceiling" is legitimate (templates.py:414).
    if len(doc.table3_decision_rules) != 5:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="BAS-02",
                target="table3",
                retryable=False,
                field_path="table3_decision_rules",
                message=f"Table 3 must have 5 rows, found {len(doc.table3_decision_rules)}.",
            )
        )
    t3_dims = [r.control_dimension for r in doc.table3_decision_rules]
    for req_dim in REQUIRED_TABLE3_DIMENSIONS:
        if req_dim not in t3_dims:
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="BAS-02",
                    target="table3",
                    retryable=False,
                    field_path="table3_decision_rules",
                    message=f"Table 3 missing required dimension '{req_dim}'.",
                )
            )
    for idx, r in enumerate(doc.table3_decision_rules):
        for field_name, val in (
            ("control_dimension", r.control_dimension),
            ("governing_rule", r.governing_rule),
            ("boundary_violation_trigger", r.boundary_violation_trigger),
            ("commercial_control_route", r.commercial_control_route),
        ):
            findings.extend(
                _check_non_empty_and_placeholders(
                    val,
                    label=f"Table 3 row '{r.control_dimension}' {field_name}",
                    target="table3",
                    retryable=False,
                    field_path=f"table3_decision_rules[{idx}].{field_name}",
                )
            )
        body_text = f"{r.governing_rule} {r.boundary_violation_trigger} {r.commercial_control_route}"
        findings.extend(
            _check_commercial_terms(
                body_text,
                variant,
                label=f"Table 3 row '{r.control_dimension}'",
                target="table3",
                retryable=False,
                field_path=f"table3_decision_rules[{idx}]",
            )
        )
        if r.control_dimension in ("Domain & Application Scope", "Core Dependency Health"):
            route_lower = r.commercial_control_route.lower()
            expected_lead = "product manager" if variant == "Programmatic" else "talent pm"
            expected_lead_label = "Product Manager" if variant == "Programmatic" else "Talent PM"
            if expected_lead not in route_lower or "delivery manager" not in route_lower or "pmo lead" not in route_lower:
                findings.append(
                    ScopeBaselineCritiqueFinding(
                        check_id="HTL-114",
                        target="table3",
                        retryable=False,
                        field_path=f"table3_decision_rules[{idx}].commercial_control_route",
                        message=(
                            f"Table 3 '{r.control_dimension}' commercial_control_route must name "
                            f"{expected_lead_label}, Delivery Manager, and PMO Lead."
                        ),
                    )
                )

    # 4. Table 4 structural + HTL-114 + commercial checks (non-retryable)
    if len(doc.table4_classification_guide) != 4:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="BAS-02",
                target="table4",
                retryable=False,
                field_path="table4_classification_guide",
                message=f"Table 4 must have 4 rows, found {len(doc.table4_classification_guide)}.",
            )
        )
    t4_classes = set(r.classification for r in doc.table4_classification_guide)
    if t4_classes != REQUIRED_CLASSIFICATIONS:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="BAS-02",
                target="table4",
                retryable=False,
                field_path="table4_classification_guide",
                message=f"Table 4 classifications mismatch: {t4_classes} vs {REQUIRED_CLASSIFICATIONS}.",
            )
        )
    for idx, r in enumerate(doc.table4_classification_guide):
        for field_name, val in (
            ("operational_characteristics", r.operational_characteristics),
            ("budget_milestone_impact", r.budget_milestone_impact),
            ("approval_pathway", r.approval_pathway),
        ):
            findings.extend(
                _check_non_empty_and_placeholders(
                    val,
                    label=f"Table 4 '{r.classification}' {field_name}",
                    target="table4",
                    retryable=False,
                    field_path=f"table4_classification_guide[{idx}].{field_name}",
                )
            )
        findings.extend(
            _check_commercial_terms(
                f"{r.operational_characteristics} {r.budget_milestone_impact} {r.approval_pathway}",
                variant,
                label=f"Table 4 '{r.classification}'",
                target="table4",
                retryable=False,
                field_path=f"table4_classification_guide[{idx}]",
            )
        )
        findings.extend(
            _check_htl_114_role_attribution(
                r.classification,
                r.approval_pathway,
                variant,
                label=f"Table 4 '{r.classification}' approval_pathway",
                target="table4",
                retryable=False,
                field_path=f"table4_classification_guide[{idx}].approval_pathway",
            )
        )

    # 5. BAS-01 fact-presence grounding against baseline (when supplied)
    if baseline is not None:
        findings.extend(_check_table1_fact_grounding(doc, baseline))

    return findings


def critique_scope_baseline_document(
    doc: ScopeBaselineDocument,
    baseline: Optional[StartupKitBaseline] = None,
) -> List[ScopeBaselineCritiqueFinding]:
    """Run full Scope Baseline self-critique across Tables 1-4, Table 5, and cross-table rules."""
    findings = critique_deterministic_tables(doc, baseline=baseline)
    findings.extend(
        critique_table5_examples(
            doc.table5_examples,
            doc.contract_variant,
            doc_model=doc,
            baseline=baseline,
        )
    )
    return findings


def validate_rendered_scope_baseline_docx(
    doc_model: ScopeBaselineDocument,
    docx_path: Path,
) -> List[ScopeBaselineCritiqueFinding]:
    """BAS-01/BAS-02: Verify rendered .docx matches the in-memory ScopeBaselineDocument model."""
    findings: List[ScopeBaselineCritiqueFinding] = []
    path = Path(docx_path)
    if not path.is_file():
        return [
            ScopeBaselineCritiqueFinding(
                check_id="DOCX-PARITY",
                target="document",
                retryable=False,
                message=f"Rendered Scope Baseline .docx not found at '{path}'.",
            )
        ]

    try:
        rendered = docx.Document(str(path))
    except Exception as exc:
        return [
            ScopeBaselineCritiqueFinding(
                check_id="DOCX-PARITY",
                target="document",
                retryable=False,
                message=f"Failed to open rendered Scope Baseline .docx: {exc}",
            )
        ]

    paragraphs_text = [_normalize_text(p.text) for p in rendered.paragraphs]
    all_para_text = "\n".join(paragraphs_text)

    if doc_model.project_name not in all_para_text:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="DOCX-PARITY",
                target="document",
                retryable=False,
                message=f"Rendered .docx missing project name '{doc_model.project_name}'.",
            )
        )
    if f"Commercial Structure: {doc_model.contract_variant}" not in all_para_text:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="DOCX-PARITY",
                target="document",
                retryable=False,
                message=f"Rendered .docx missing contract variant '{doc_model.contract_variant}'.",
            )
        )

    for heading in REQUIRED_DOCX_HEADINGS:
        if not any(heading in p for p in paragraphs_text):
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="DOCX-PARITY",
                    target="document",
                    retryable=False,
                    message=f"Rendered .docx missing required section heading '{heading}'.",
                )
            )

    if len(rendered.tables) < 6:
        findings.append(
            ScopeBaselineCritiqueFinding(
                check_id="DOCX-PARITY",
                target="document",
                retryable=False,
                message=f"Rendered .docx expected at least 6 tables (callout + 5 content tables), found {len(rendered.tables)}.",
            )
        )
        return findings

    expected_tables: List[Tuple[str, int, List[List[str]]]] = [
        (
            "Table 1",
            3,
            [[r.dimension, r.authorized_work, r.excluded_scope] for r in doc_model.table1_summary],
        ),
        (
            "Table 2",
            4,
            [
                [r.classification, r.trigger_condition, r.governance_action, r.commercial_impact]
                for r in doc_model.table2_change_matrix
            ],
        ),
        (
            "Table 3",
            4,
            [
                [r.control_dimension, r.governing_rule, r.boundary_violation_trigger, r.commercial_control_route]
                for r in doc_model.table3_decision_rules
            ],
        ),
        (
            "Table 4",
            4,
            [
                [r.classification, r.operational_characteristics, r.budget_milestone_impact, r.approval_pathway]
                for r in doc_model.table4_classification_guide
            ],
        ),
        (
            "Table 5",
            4,
            [
                [r.classification, r.scenario_description, r.analysis, r.resolution_and_governance]
                for r in doc_model.table5_examples
            ],
        ),
    ]

    for idx, (table_name, expected_cols, expected_rows) in enumerate(expected_tables, start=1):
        rendered_table = rendered.tables[idx]
        expected_row_count = 1 + len(expected_rows)
        if len(rendered_table.rows) != expected_row_count:
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="DOCX-PARITY",
                    target="document",
                    retryable=False,
                    message=f"Rendered .docx {table_name} expected {expected_row_count} rows, found {len(rendered_table.rows)}.",
                )
            )
            continue

        if len(rendered_table.columns) != expected_cols:
            findings.append(
                ScopeBaselineCritiqueFinding(
                    check_id="DOCX-PARITY",
                    target="document",
                    retryable=False,
                    message=f"Rendered .docx {table_name} expected {expected_cols} columns, found {len(rendered_table.columns)}.",
                )
            )
            continue

        for r_idx, expected_cells in enumerate(expected_rows, start=1):
            row_cells = rendered_table.rows[r_idx].cells
            for c_idx, expected_val in enumerate(expected_cells):
                actual_val = _normalize_text(row_cells[c_idx].text)
                norm_expected = _normalize_text(expected_val)
                if actual_val != norm_expected:
                    findings.append(
                        ScopeBaselineCritiqueFinding(
                            check_id="DOCX-PARITY",
                            target="document",
                            retryable=False,
                            field_path=f"{table_name}[R{r_idx}C{c_idx}]",
                            message=(
                                f"Rendered .docx {table_name} row {r_idx} col {c_idx} does not match model "
                                f"(expected '{norm_expected[:80]}', got '{actual_val[:80]}')."
                            ),
                        )
                    )

    return findings


def format_scope_baseline_escalation_notes(
    findings: Sequence[ScopeBaselineCritiqueFinding],
    attempts: int = 0,
) -> List[str]:
    """Format unresolved Scope Baseline critique findings for Fact Review escalation."""
    notes: List[str] = []
    retry_word = "retry" if attempts == 1 else "retries"
    for f in findings:
        if f.retryable and attempts > 0:
            notes.append(
                f"{f.check_id} ({f.target}): still unresolved after {attempts} Table 5 {retry_word}. {f.message}"
            )
        else:
            notes.append(f"{f.check_id} ({f.target}): {f.message}")
    return notes


def validate_table5_examples(examples: List[PracticalDecisionExample], variant: str) -> List[str]:
    """Validate Table 5 examples for structural completeness and commercial framing."""
    findings = []
    if len(examples) != 4:
        findings.append(f"Table 5 must have exactly 4 examples, found {len(examples)}.")
    
    seen_classes = set(e.classification for e in examples)
    if seen_classes != REQUIRED_CLASSIFICATIONS:
        missing = REQUIRED_CLASSIFICATIONS - seen_classes
        extra = seen_classes - REQUIRED_CLASSIFICATIONS
        findings.append(f"Table 5 classifications mismatch. Missing: {missing}, Extra: {extra}")

    # Check commercial framing in examples
    is_fixed = variant == "Fixed Bid"
    for ex in examples:
        text_to_check = f"{ex.scenario_description} {ex.analysis} {ex.resolution_and_governance}"
        if is_fixed:
            for pat in BANNED_FIXED_BID_TERMS:
                if re.search(pat, text_to_check, re.IGNORECASE):
                    findings.append(f"Fixed Bid example for '{ex.classification}' mentions forbidden T&M term matching '{pat}'.")
        elif variant == "Time and Materials":
            for pat in BANNED_TM_TERMS:
                if re.search(pat, text_to_check, re.IGNORECASE):
                    findings.append(f"Time and Materials example for '{ex.classification}' mentions forbidden Fixed Bid term matching '{pat}'.")
        elif variant == "Programmatic":
            for pat in BANNED_TM_TERMS:
                if re.search(pat, text_to_check, re.IGNORECASE):
                    findings.append(f"Programmatic example for '{ex.classification}' mentions forbidden Fixed Bid term matching '{pat}'.")

    return findings


def validate_scope_baseline_document(
    doc: ScopeBaselineDocument,
    baseline: Optional[StartupKitBaseline] = None,
) -> List[str]:
    """Validate full Scope Baseline document model (delegates to structured self-critique)."""
    return [f.message for f in critique_scope_baseline_document(doc, baseline=baseline)]
