"""RES-01/RES-02: Narrow-prompt Resolver retry loop for flagged extraction findings."""

import copy
import json
import logging
import re
from datetime import date
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from pydantic import BaseModel

from src.config import config
from src.core.interfaces import ILLMClient
from src.core.models import (
    ExtractedDocument,
    StartupKitBaseline,
    ValidationFinding,
    ValidationReport,
)
from src.llm.parsers import format_documents_for_prompt
from src.llm.validation import validate_and_repair_baseline

logger = logging.getLogger(__name__)

_PATH_TOKEN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")

_RESOLVER_SYSTEM_PROMPT = (
    "You are a precision data-extraction verifier. "
    "Re-extract ONLY the single requested field from the provided source documents. "
    "Do not invent facts not supported by the source documents. "
    "Return a JSON object matching the requested schema with the exact field_path echoed back."
)


class _FieldPatch(BaseModel):
    """Structured single-field patch returned by a narrow Resolver retry call."""

    field_path: str
    value: Optional[Union[str, int, float, bool, List[str]]] = None


def _select_retryable_findings(report: ValidationReport) -> List[ValidationFinding]:
    """Return error/warning findings that carry an unambiguous single field_path."""
    return [
        finding
        for finding in report.findings
        if finding.severity in ("error", "warning") and finding.field_path is not None
    ]


def _finding_key(finding: ValidationFinding) -> Tuple[str, Optional[str], Optional[str]]:
    """Stable identity key used to check whether a specific finding cleared."""
    return (finding.invariant_id, finding.field_path, finding.item_id)


def _parse_field_path(field_path: str) -> List[Union[str, int]]:
    """Parse a dotted/indexed field path like 'sow_stories_catalogue[2].phase'."""
    tokens: List[Union[str, int]] = []
    pos = 0
    for match in _PATH_TOKEN_RE.finditer(field_path):
        start, end = match.span()
        between = field_path[pos:start]
        if between not in ("", "."):
            raise ValueError(f"Invalid field_path syntax: {field_path!r}")
        attr, idx = match.groups()
        if attr is not None:
            tokens.append(attr)
        else:
            tokens.append(int(idx))
        pos = end
    if pos != len(field_path) or not tokens:
        raise ValueError(f"Invalid field_path syntax: {field_path!r}")
    return tokens


def _get_field_value(obj: Any, field_path: str) -> Any:
    """Resolve a dotted/indexed field_path on a Pydantic model."""
    current = obj
    for token in _parse_field_path(field_path):
        if isinstance(token, int):
            current = current[token]
        else:
            current = getattr(current, token)
    return current


def _coerce_date_if_needed(parent: Any, attr_name: str, value: Any) -> Any:
    """Coerce ISO date strings when targeting a date / Optional[date] field."""
    if not isinstance(value, str):
        return value
    fields = getattr(type(parent), "model_fields", {})
    field_info = fields.get(attr_name)
    if field_info is None:
        return value
    annotation = field_info.annotation
    if annotation is date or (
        hasattr(annotation, "__args__") and date in annotation.__args__
    ):
        return date.fromisoformat(value)
    return value


def _set_field_value(obj: Any, field_path: str, value: Any) -> None:
    """Assign a value at a dotted/indexed field_path on a copied Pydantic model."""
    tokens = _parse_field_path(field_path)
    parent = obj
    for token in tokens[:-1]:
        if isinstance(token, int):
            parent = parent[token]
        else:
            parent = getattr(parent, token)
    leaf = tokens[-1]
    if isinstance(leaf, int):
        parent[leaf] = value
    else:
        coerced = _coerce_date_if_needed(parent, leaf, value)
        setattr(parent, leaf, coerced)


def _collect_changed_paths(before: Any, after: Any, prefix: str = "") -> Set[str]:
    """Recursively collect leaf paths whose values differ between two snapshots."""
    if isinstance(before, dict) and isinstance(after, dict):
        changed: Set[str] = set()
        for key in set(before.keys()) | set(after.keys()):
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            if key not in before or key not in after:
                changed.add(child_prefix)
            else:
                changed.update(_collect_changed_paths(before[key], after[key], child_prefix))
        return changed
    if isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            return {prefix}
        changed = set()
        for idx, (item_b, item_a) in enumerate(zip(before, after)):
            child_prefix = f"{prefix}[{idx}]"
            changed.update(_collect_changed_paths(item_b, item_a, child_prefix))
        return changed
    if before != after:
        return {prefix}
    return set()


def _assert_only_allowed_paths_changed(
    before: StartupKitBaseline,
    after: StartupKitBaseline,
    allowed_paths: Set[str],
) -> None:
    """Guarantee structurally that only allowlisted field_paths mutated (RES-01)."""
    before_dump = before.model_dump(mode="python", exclude={"validation_report"})
    after_dump = after.model_dump(mode="python", exclude={"validation_report"})
    changed = _collect_changed_paths(before_dump, after_dump)
    unexpected = changed - allowed_paths
    if unexpected:
        raise AssertionError(
            f"Resolver patch modified non-allowlisted field(s): {sorted(unexpected)} "
            f"(allowed: {sorted(allowed_paths)})"
        )


def _apply_allowlisted_patch(
    baseline: StartupKitBaseline,
    field_path: str,
    value: Any,
    allowed_paths: Set[str],
) -> StartupKitBaseline:
    """Apply a single-field patch onto a deepcopy of baseline under strict allowlist guard."""
    if field_path not in allowed_paths:
        raise AssertionError(
            f"Refusing to patch non-allowlisted field_path {field_path!r} "
            f"(allowed: {sorted(allowed_paths)})"
        )
    candidate = copy.deepcopy(baseline)
    _set_field_value(candidate, field_path, value)
    _assert_only_allowed_paths_changed(baseline, candidate, allowed_paths)
    return candidate


def _build_targeted_prompt(
    finding: ValidationFinding,
    current_value: Any,
    documents: List[ExtractedDocument],
) -> str:
    """Build a narrow single-field re-extraction prompt for one flagged finding."""
    docs_text = format_documents_for_prompt(documents)
    serialized_current = json.dumps(current_value, default=str)
    item_line = f"- Item ID: {finding.item_id}\n" if finding.item_id else ""
    expected_line = f"- Expected: {finding.expected}\n" if finding.expected else ""
    found_line = f"- Found: {finding.found}\n" if finding.found is not None else ""
    return (
        "Re-extract ONLY the single flagged field described below.\n\n"
        "Flagged finding:\n"
        f"- Invariant: {finding.invariant_id}\n"
        f"- Field path: {finding.field_path}\n"
        f"{item_line}"
        f"{expected_line}"
        f"{found_line}"
        f"- Issue: {finding.message}\n"
        f"- Current value: {serialized_current}\n\n"
        "Instructions:\n"
        f"1. Return field_path='{finding.field_path}'.\n"
        "2. Return only the corrected value for that single field based strictly on the documents.\n"
        "3. Do not modify or reference any other fields.\n\n"
        f"Source documents:\n{docs_text}"
    )


def _format_escalation_notes(
    remaining_findings: List[ValidationFinding],
    attempts_by_key: Dict[Tuple[str, Optional[str], Optional[str]], int],
) -> List[str]:
    """Format concise human-readable escalation notes for Fact Review (RES-02)."""
    notes: List[str] = []
    for finding in remaining_findings:
        key = _finding_key(finding)
        if finding.field_path is not None:
            attempts = attempts_by_key.get(key, 0)
            retry_word = "retry" if attempts == 1 else "retries"
            notes.append(
                f"{finding.invariant_id} ({finding.field_path}): still unresolved after "
                f"{attempts} extraction {retry_word}. {finding.message}"
            )
        else:
            notes.append(
                f"{finding.invariant_id}: escalated without retry (not a single-field target). "
                f"{finding.message}"
            )
    return notes


def resolve_extraction_findings(
    baseline: StartupKitBaseline,
    validation_report: ValidationReport,
    documents: List[ExtractedDocument],
    llm_client: ILLMClient,
    date_conflict_warning: Optional[str] = None,
    max_retries: Optional[int] = None,
) -> Tuple[StartupKitBaseline, ValidationReport, Optional[List[str]]]:
    """Retry flagged single-field validation findings with narrow LLM prompts (RES-01/RES-02).

    Each flagged finding with ``severity in ("error", "warning")`` and a non-null
    ``field_path`` is retried up to ``max_retries`` times (defaulting to
    ``config.max_extraction_retries``). Patches are applied onto a ``deepcopy`` under
    a strict allowlist assertion so unrelated fields cannot drift. Each candidate is
    re-validated via ``validate_and_repair_baseline`` and accepted only if the target
    finding actually clears. Unresolved findings after exhaustion are returned as
    human-readable ``escalation_notes`` for Fact Review.
    """
    retries_limit = max(
        0,
        config.max_extraction_retries if max_retries is None else max_retries,
    )
    current_baseline = baseline
    current_report = validation_report
    attempts_by_key: Dict[Tuple[str, Optional[str], Optional[str]], int] = {}

    retryable_findings = _select_retryable_findings(current_report)
    for finding in retryable_findings:
        target_path = finding.field_path
        assert target_path is not None
        key = _finding_key(finding)

        # Skip if an earlier retry in this pass already cleared this finding.
        still_open = any(
            f.severity in ("error", "warning") and _finding_key(f) == key
            for f in current_report.findings
        )
        if not still_open:
            continue

        resolved = False
        for attempt in range(1, retries_limit + 1):
            attempts_by_key[key] = attempt
            try:
                current_value = _get_field_value(current_baseline, target_path)
            except (AttributeError, IndexError, KeyError, ValueError) as exc:
                logger.warning(
                    "Resolver could not read field_path %r for %s: %s",
                    target_path,
                    finding.invariant_id,
                    exc,
                )
                break

            prompt = _build_targeted_prompt(finding, current_value, documents)
            try:
                patch = llm_client.generate_structured(
                    prompt=prompt,
                    schema=_FieldPatch,
                    system_prompt=_RESOLVER_SYSTEM_PROMPT,
                )
            except Exception as exc:
                logger.warning(
                    "Resolver retry %d/%d failed for %s (%s): %s",
                    attempt,
                    retries_limit,
                    finding.invariant_id,
                    target_path,
                    exc,
                )
                continue

            if patch.field_path != target_path:
                logger.warning(
                    "Resolver retry %d/%d returned mismatched field_path %r (expected %r); ignoring.",
                    attempt,
                    retries_limit,
                    patch.field_path,
                    target_path,
                )
                continue

            candidate = _apply_allowlisted_patch(
                current_baseline,
                target_path,
                patch.value,
                allowed_paths={target_path},
            )
            candidate_report = validate_and_repair_baseline(
                candidate,
                date_conflict_warning=date_conflict_warning,
            )

            target_still_flagged = any(
                f.severity in ("error", "warning") and _finding_key(f) == key
                for f in candidate_report.findings
            )
            if not target_still_flagged:
                logger.info(
                    "Resolver cleared %s (%s) on attempt %d/%d.",
                    finding.invariant_id,
                    target_path,
                    attempt,
                    retries_limit,
                )
                current_baseline = candidate
                current_report = candidate_report
                resolved = True
                break

        if not resolved:
            logger.info(
                "Resolver exhausted retries (%d) for %s (%s); leaving field unchanged for Fact Review.",
                retries_limit,
                finding.invariant_id,
                target_path,
            )

    remaining_findings = [
        f for f in current_report.findings if f.severity in ("error", "warning")
    ]
    escalation_notes = (
        _format_escalation_notes(remaining_findings, attempts_by_key)
        if remaining_findings
        else None
    )
    return current_baseline, current_report, escalation_notes
