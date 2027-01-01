"""RES-01/RES-02: Narrow-prompt Resolver retry loop for flagged extraction findings."""

import copy
import inspect
import json
import logging
import re
import uuid
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union
from typing_extensions import TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, StateGraph
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel

from src.config import config
from src.core import models as core_models
from src.core.interfaces import ILLMClient
from src.core.models import (
    ExtractedDocument,
    StartupKitBaseline,
    ValidationFinding,
    ValidationReport,
)
from src.llm.fidelity_audit import (
    PROVENANCE_GROUNDED_PRIMARY,
    PROVENANCE_GROUNDED_SUPPORTING,
    PROVENANCE_SUPPORTING_CONFLICTS_SOW,
    PROVENANCE_UNGROUNDED,
    audit_extraction_fidelity,
)
from src.llm.parsers import format_documents_for_prompt
from src.llm.validation import validate_and_repair_baseline

logger = logging.getLogger(__name__)

_PATH_TOKEN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")
_FIDELITY_TAG_RE = re.compile(r"^\[([a-z0-9_]+)\]")
_RAID_DUE_DATE_PATH_RE = re.compile(r"^raid_items\[\d+\]\.due_date$")
_FIDELITY_TIER_RANK: Dict[str, int] = {
    PROVENANCE_GROUNDED_PRIMARY: 0,
    PROVENANCE_GROUNDED_SUPPORTING: 1,
    PROVENANCE_UNGROUNDED: 2,
    PROVENANCE_SUPPORTING_CONFLICTS_SOW: 3,
}
_NON_RETRYABLE_FIELD_PATHS: Set[str] = {"source_corpus"}
_NON_SINGLE_FIELD_ESCALATION_LABELS: Dict[str, str] = {
    "INV-01": "human decision required",
    "INV-38": "human decision required",
    "INV-39": "granularity/re-extraction check",
}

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


FindingKey = Tuple[str, Optional[str], Optional[str]]


class ResolverState(TypedDict):
    """LangGraph state for the RES-01/RES-02 single-field Resolver retry graph.

    Note: ``llm_client`` is passed via ``RunnableConfig["configurable"]["llm_client"]``
    rather than stored in state because LangGraph's ``MemorySaver`` serializes state
    via msgpack and cannot serialize arbitrary ``ILLMClient`` instances.
    ``attempts_by_key`` uses JSON-encoded string keys for the same serialization safety.
    """

    current_baseline: StartupKitBaseline
    current_report: ValidationReport
    documents: List[ExtractedDocument]
    date_conflict_warning: Optional[str]
    max_retries: int
    retryable_findings: List[ValidationFinding]
    finding_index: int
    attempts_by_key: Dict[str, int]
    auto_clear_notes: List[str]
    escalation_notes: Optional[List[str]]


def _encode_finding_key(key: FindingKey) -> str:
    return json.dumps(list(key))


def _decode_finding_key(encoded: str) -> FindingKey:
    invariant_id, field_path, item_id = json.loads(encoded)
    return (invariant_id, field_path, item_id)


def _allowed_msgpack_modules() -> List[Tuple[str, str]]:
    """Return explicit (module, name) allowlist for Pydantic models in ResolverState."""
    allowed: List[Tuple[str, str]] = []
    for name, obj in inspect.getmembers(core_models):
        if inspect.isclass(obj) and getattr(obj, "__module__", None) == core_models.__name__:
            allowed.append((core_models.__name__, name))
    return allowed


def _build_memory_checkpointer() -> MemorySaver:
    """Create an in-memory LangGraph checkpointer configured for core model types."""
    serde = JsonPlusSerializer(allowed_msgpack_modules=_allowed_msgpack_modules())
    return MemorySaver(serde=serde)


def _select_retryable_findings(report: ValidationReport) -> List[ValidationFinding]:
    """Return error/warning findings that carry an unambiguous single field_path."""
    return [
        finding
        for finding in report.findings
        if (
            finding.severity in ("error", "warning")
            and finding.field_path is not None
            and finding.field_path not in _NON_RETRYABLE_FIELD_PATHS
        )
    ]


def _finding_key(finding: ValidationFinding) -> FindingKey:
    """Stable identity key used to check whether a specific finding cleared."""
    return (finding.invariant_id, finding.field_path, finding.item_id)


def _fidelity_tier_from_finding(finding: ValidationFinding) -> Optional[str]:
    match = _FIDELITY_TAG_RE.match((finding.message or "").strip())
    return match.group(1) if match else None


def _worst_fidelity_tier(findings: Sequence[ValidationFinding]) -> int:
    worst = 0
    for f in findings:
        if f.severity not in ("error", "warning"):
            continue
        tier = _fidelity_tier_from_finding(f)
        rank = _FIDELITY_TIER_RANK.get(tier or "", 2)
        if rank > worst:
            worst = rank
    return worst


def _fidelity_finding_signature(
    finding: ValidationFinding,
) -> Tuple[str, Optional[str], Optional[str], Optional[str]]:
    tier = _fidelity_tier_from_finding(finding)
    return (finding.severity, tier, finding.found, finding.expected)


def build_resolver_retry_hook(
    max_retries: Optional[int] = None,
) -> Callable[
    [StartupKitBaseline, ValidationReport, List[ExtractedDocument], ILLMClient, Optional[str]],
    Tuple[StartupKitBaseline, ValidationReport, Optional[List[str]]],
]:
    """Build a ``RetryHook`` bound to ``resolve_extraction_findings`` (RES-08)."""
    effective_retries = config.max_extraction_retries if max_retries is None else max_retries

    def _hook(
        baseline: StartupKitBaseline,
        validation_report: ValidationReport,
        documents: List[ExtractedDocument],
        llm_client: ILLMClient,
        date_conflict_warning: Optional[str],
    ) -> Tuple[StartupKitBaseline, ValidationReport, Optional[List[str]]]:
        return resolve_extraction_findings(
            baseline=baseline,
            validation_report=validation_report,
            documents=documents,
            llm_client=llm_client,
            date_conflict_warning=date_conflict_warning,
            max_retries=effective_retries,
        )

    return _hook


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
        if (
            finding.field_path is not None
            and finding.field_path not in _NON_RETRYABLE_FIELD_PATHS
        ):
            attempts = attempts_by_key.get(key, 0)
            retry_word = "retry" if attempts == 1 else "retries"
            notes.append(
                f"{finding.invariant_id} ({finding.field_path}): still unresolved after "
                f"{attempts} extraction {retry_word}. {finding.message}"
            )
        else:
            reason = _NON_SINGLE_FIELD_ESCALATION_LABELS.get(
                finding.invariant_id,
                "not a single-field target",
            )
            target = (
                f"{finding.invariant_id} ({finding.field_path})"
                if finding.field_path is not None
                else finding.invariant_id
            )
            notes.append(
                f"{target}: escalated without retry ({reason}). "
                f"{finding.message}"
            )
    return notes


def _is_finding_open(report: ValidationReport, key: FindingKey) -> bool:
    return any(
        f.severity in ("error", "warning") and _finding_key(f) == key
        for f in report.findings
    )


def _resolve_next_open_index(
    retryable_findings: Sequence[ValidationFinding],
    current_report: ValidationReport,
    start_index: int,
    attempts_by_key: Dict[str, int],
    max_retries: int,
) -> Optional[int]:
    """Return the index of the next open retryable finding with remaining attempts."""
    if max_retries <= 0:
        return None
    for idx in range(start_index, len(retryable_findings)):
        finding = retryable_findings[idx]
        key = _finding_key(finding)
        if not _is_finding_open(current_report, key):
            continue
        if attempts_by_key.get(_encode_finding_key(key), 0) < max_retries:
            return idx
    return None


def _resolver_router(state: ResolverState) -> str:
    """Route back to ``resolver_node`` while retryable findings have attempts left."""
    next_idx = _resolve_next_open_index(
        retryable_findings=state["retryable_findings"],
        current_report=state["current_report"],
        start_index=state["finding_index"],
        attempts_by_key=state["attempts_by_key"],
        max_retries=state["max_retries"],
    )
    return "resolver_node" if next_idx is not None else "finalize"


def _resolver_node(state: ResolverState, config: RunnableConfig) -> Dict[str, Any]:
    """Execute one single-field ``_FieldPatch`` attempt for the active finding."""
    configurable = config.get("configurable", {})
    llm_client: Optional[ILLMClient] = configurable.get("llm_client")
    if llm_client is None:
        raise ValueError("resolver_node requires config['configurable']['llm_client'].")

    retryable_findings = state["retryable_findings"]
    finding_index = state["finding_index"]
    current_baseline = state["current_baseline"]
    current_report = state["current_report"]
    documents = state["documents"]
    date_conflict_warning = state["date_conflict_warning"]
    retries_limit = state["max_retries"]
    attempts_by_key = dict(state["attempts_by_key"])
    auto_clear_notes = list(state["auto_clear_notes"])

    next_idx = _resolve_next_open_index(
        retryable_findings=retryable_findings,
        current_report=current_report,
        start_index=finding_index,
        attempts_by_key=attempts_by_key,
        max_retries=retries_limit,
    )
    if next_idx is None:
        return {"finding_index": len(retryable_findings)}

    finding = retryable_findings[next_idx]
    target_path = finding.field_path
    assert target_path is not None
    key = _finding_key(finding)
    encoded_key = _encode_finding_key(key)
    attempt = attempts_by_key.get(encoded_key, 0) + 1
    attempts_by_key[encoded_key] = attempt

    def _finish_finding(
        *,
        baseline_val: StartupKitBaseline = current_baseline,
        report_val: ValidationReport = current_report,
        resolved: bool = False,
    ) -> Dict[str, Any]:
        if not resolved:
            logger.warning(
                "Resolver exhausted retries (%d) for %s (%s); leaving field unchanged for Fact Review.",
                retries_limit,
                finding.invariant_id,
                target_path,
            )
        return {
            "current_baseline": baseline_val,
            "current_report": report_val,
            "finding_index": next_idx + 1,
            "attempts_by_key": attempts_by_key,
            "auto_clear_notes": auto_clear_notes,
        }

    def _retry_or_exhaust() -> Dict[str, Any]:
        if attempt >= retries_limit:
            return _finish_finding(resolved=False)
        return {
            "finding_index": next_idx,
            "attempts_by_key": attempts_by_key,
            "auto_clear_notes": auto_clear_notes,
        }

    try:
        current_value = _get_field_value(current_baseline, target_path)
    except (AttributeError, IndexError, KeyError, ValueError) as exc:
        logger.warning(
            "Resolver could not read field_path %r for %s: %s",
            target_path,
            finding.invariant_id,
            exc,
        )
        return _finish_finding(resolved=False)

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
        return _retry_or_exhaust()

    # Invariant 2: reject any _FieldPatch whose echoed field_path != target_path.
    if patch.field_path != target_path:
        logger.warning(
            "Resolver retry %d/%d returned mismatched field_path %r (expected %r); ignoring.",
            attempt,
            retries_limit,
            patch.field_path,
            target_path,
        )
        return _retry_or_exhaust()

    logger.warning(
        "Resolver retry %d/%d generated _FieldPatch for %s (%s): %r -> %r.",
        attempt,
        retries_limit,
        finding.invariant_id,
        target_path,
        current_value,
        patch.value,
    )

    # Invariant 3: BAS-12 non-regression gate (before snapshot).
    before_fidelity = audit_extraction_fidelity(
        current_baseline,
        documents,
        field_paths={target_path},
    )
    before_worst_tier = _worst_fidelity_tier(before_fidelity)
    before_sigs = {
        _fidelity_finding_signature(f)
        for f in before_fidelity
        if f.severity in ("error", "warning")
    }

    # Invariant 1: strict allowlist patch guard on a deepcopy of current_baseline.
    candidate = _apply_allowlisted_patch(
        current_baseline,
        target_path,
        patch.value,
        allowed_paths={target_path},
    )

    # Invariant 4: re-validation via validate_and_repair_baseline.
    candidate_report = validate_and_repair_baseline(
        candidate,
        date_conflict_warning=date_conflict_warning,
    )

    # Invariant 3: BAS-12 non-regression gate (after snapshot on patched field only).
    after_fidelity = audit_extraction_fidelity(
        candidate,
        documents,
        field_paths={target_path},
    )
    after_worst_tier = _worst_fidelity_tier(after_fidelity)
    after_sigs = {
        _fidelity_finding_signature(f)
        for f in after_fidelity
        if f.severity in ("error", "warning")
    }
    new_fidelity_findings = after_sigs - before_sigs
    if after_worst_tier > before_worst_tier or new_fidelity_findings:
        logger.warning(
            "Resolver retry %d/%d for %s (%s) rejected due to BAS-12 fidelity regression "
            "(tier %d -> %d, %d new finding(s)).",
            attempt,
            retries_limit,
            finding.invariant_id,
            target_path,
            before_worst_tier,
            after_worst_tier,
            len(new_fidelity_findings),
        )
        return _retry_or_exhaust()

    # Preserve unrelated BAS-12 findings from current_report and replace target_path's.
    preserved_fidelity = [
        f
        for f in current_report.findings
        if f.invariant_id == "BAS-12" and f.field_path != target_path
    ]
    candidate_report.findings.extend(preserved_fidelity)
    candidate_report.findings.extend(after_fidelity)

    # Invariant 4: accept patch only if the target finding no longer appears at error/warning.
    if not _is_finding_open(candidate_report, key):
        logger.warning(
            "Resolver retry %d/%d ACCEPTED for %s (%s); finding cleared.",
            attempt,
            retries_limit,
            finding.invariant_id,
            target_path,
        )
        # Invariant 5: auto-clear INFO note for ungrounded raid_items[i].due_date cleared to None.
        if (
            finding.invariant_id == "BAS-12"
            and _RAID_DUE_DATE_PATH_RE.match(target_path)
            and current_value is not None
            and patch.value is None
        ):
            auto_clear_notes.append(
                f"INFO (auto-cleared): BAS-12 ({target_path}) — Resolver removed ungrounded "
                f"due date '{current_value}' (no matching date in source documents). "
                f"Confirm no due date should apply, or enter one in Fact Review."
            )
        return _finish_finding(
            baseline_val=candidate,
            report_val=candidate_report,
            resolved=True,
        )

    logger.warning(
        "Resolver retry %d/%d REJECTED for %s (%s); finding still flagged after re-validation.",
        attempt,
        retries_limit,
        finding.invariant_id,
        target_path,
    )
    return _retry_or_exhaust()


def _finalize_node(state: ResolverState) -> Dict[str, Any]:
    """Terminal node: format escalation and auto-clear notes (Invariant 6)."""
    current_report = state["current_report"]
    attempts_by_key = {
        _decode_finding_key(k): v for k, v in state["attempts_by_key"].items()
    }
    remaining_findings = [
        f for f in current_report.findings if f.severity in ("error", "warning")
    ]
    notes: List[str] = []
    if remaining_findings:
        notes.extend(_format_escalation_notes(remaining_findings, attempts_by_key))
    if state["auto_clear_notes"]:
        notes.extend(state["auto_clear_notes"])
    return {"escalation_notes": notes if notes else None}


def build_resolver_graph(
    checkpointer: Optional[BaseCheckpointSaver] = None,
    interrupt_before: Optional[Sequence[str]] = None,
    interrupt_after: Optional[Sequence[str]] = None,
):
    """Compile the LangGraph ``StateGraph`` for the RES-01/RES-02 Resolver retry loop."""
    graph = StateGraph(ResolverState)
    graph.add_node("resolver_node", _resolver_node)
    graph.add_node("finalize", _finalize_node)
    graph.set_conditional_entry_point(
        _resolver_router,
        {"resolver_node": "resolver_node", "finalize": "finalize"},
    )
    graph.add_conditional_edges(
        "resolver_node",
        _resolver_router,
        {"resolver_node": "resolver_node", "finalize": "finalize"},
    )
    graph.add_edge("finalize", END)

    effective_checkpointer = _build_memory_checkpointer() if checkpointer is None else checkpointer
    return graph.compile(
        checkpointer=effective_checkpointer,
        interrupt_before=list(interrupt_before) if interrupt_before else None,
        interrupt_after=list(interrupt_after) if interrupt_after else None,
    )


def resolve_extraction_findings(
    baseline: StartupKitBaseline,
    validation_report: ValidationReport,
    documents: List[ExtractedDocument],
    llm_client: ILLMClient,
    date_conflict_warning: Optional[str] = None,
    max_retries: Optional[int] = None,
) -> Tuple[StartupKitBaseline, ValidationReport, Optional[List[str]]]:
    """Retry flagged single-field validation findings with narrow LLM prompts (RES-01/RES-02).

    Implemented internally as a LangGraph ``StateGraph`` (``resolver_node`` +
    ``resolver_router`` + ``finalize``) with an in-memory ``MemorySaver`` checkpointer
    (ARCH-03 Phase 1). Each graph step performs at most one single-field ``_FieldPatch``
    attempt under all 6 RES-01/RES-02/RES-08/RES-10 behavioral invariants.
    """
    retries_limit = max(
        0,
        config.max_extraction_retries if max_retries is None else max_retries,
    )
    retryable_findings = _select_retryable_findings(validation_report)
    if retryable_findings:
        logger.warning(
            "Resolver selected %d retry-eligible finding(s): %s (max_retries=%d).",
            len(retryable_findings),
            [f"{f.invariant_id}:{f.field_path}" for f in retryable_findings],
            retries_limit,
        )
    if retries_limit == 0:
        for finding in retryable_findings:
            logger.warning(
                "Resolver exhausted retries (0) for %s (%s); leaving field unchanged for Fact Review.",
                finding.invariant_id,
                finding.field_path,
            )

    initial_state: ResolverState = {
        "current_baseline": baseline,
        "current_report": validation_report,
        "documents": documents,
        "date_conflict_warning": date_conflict_warning,
        "max_retries": retries_limit,
        "retryable_findings": retryable_findings,
        "finding_index": 0,
        "attempts_by_key": {},
        "auto_clear_notes": [],
        "escalation_notes": None,
    }
    recursion_limit = max(25, len(retryable_findings) * max(1, retries_limit) * 2 + 10)
    app = build_resolver_graph()
    final_state = app.invoke(
        initial_state,
        config={
            "configurable": {
                "thread_id": f"resolver-{uuid.uuid4()}",
                "llm_client": llm_client,
            },
            "recursion_limit": recursion_limit,
        },
    )
    return (
        final_state["current_baseline"],
        final_state["current_report"],
        final_state["escalation_notes"],
    )
