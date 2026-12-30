"""Structured LLM extraction and validation for Schedule milestone predecessors (SCH-05)."""

import logging
import re
from typing import Dict, List, Literal, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from src.core.interfaces import ILLMClient
from src.core.models import (
    DependencyAssumptionItem,
    Milestone,
    RiskAssumption,
    SOWInterpretationSummary,
)

logger = logging.getLogger(__name__)


class MilestoneDependencyLink(BaseModel):
    """A single structured milestone predecessor dependency grounded in source text."""

    milestone_id: str = Field(
        description="ID of the dependent milestone (e.g., 'M2')."
    )
    predecessor_milestone_id: str = Field(
        description="ID of the prerequisite milestone that must finish/be accepted before milestone_id begins (e.g., 'M1')."
    )
    link_type: Literal["milestone_acceptance_gate", "sequential_gate_assumption"] = Field(
        description=(
            "Use 'milestone_acceptance_gate' when a milestone's dependency text directly references "
            "another milestone or phase as a prerequisite gate. Use 'sequential_gate_assumption' "
            "when text states milestones/phases run or execute sequentially or each gates the next."
        )
    )
    source_text: str = Field(
        description="Exact verbatim text copied from the supplied inputs supporting this dependency."
    )
    source_item_id: Optional[str] = Field(
        default=None,
        description="Optional ID of the tracked assumption/dependency/RAID item (e.g., 'ASM-01', 'DEP-01') if applicable.",
    )


class ScheduleDependencyExtraction(BaseModel):
    """Structured extraction container for Schedule milestone predecessor links."""

    links: List[MilestoneDependencyLink] = Field(
        default_factory=list,
        description="All grounded milestone-to-milestone predecessor links inferred from the supplied texts.",
    )


DEPENDENCY_SYSTEM_PROMPT = """You are an expert PMO Delivery Lead analyzing project milestones, dependencies, and assumptions to extract the milestone predecessor graph.
Your ONLY job is to identify true milestone-to-milestone predecessor relationships strictly grounded in the supplied text.
Do NOT compute or invent dates. Do NOT invent dependencies that are not supported verbatim by the supplied text."""

DEPENDENCY_PROMPT_TEMPLATE = """Extract all milestone-to-milestone predecessor links from the supplied project milestone data below.

MILESTONES (in delivery order):
{milestones_block}

TRACKED DEPENDENCIES & ASSUMPTIONS:
{deps_block}

SOW INTERPRETATION ASSUMPTIONS & DEPENDENCIES:
{sow_interp_block}

RAID ITEMS:
{raid_block}

RULES:
1. Only emit links where BOTH `milestone_id` and `predecessor_milestone_id` are exact milestone IDs from the MILESTONES list above.
2. NEVER emit external client tasks (e.g., Jira tickets, client API access, schema delivery, security reviews) as milestone predecessors.
3. NEVER emit self-links (`milestone_id == predecessor_milestone_id`) or forward links (a milestone cannot depend on a later milestone in the delivery order above).
4. Set `link_type`:
   - `"milestone_acceptance_gate"`: when a milestone's `key_dependencies` or `critical_path_assumptions` directly references another milestone/phase as a prerequisite (e.g., `"P1 Foundation accepted"` on M2).
   - `"sequential_gate_assumption"`: when a statement indicates milestones/phases proceed sequentially or each milestone is an acceptance gate for the next (e.g., `"Work executes sequentially across the three delivery phases."` or `"Milestones run in sequence."`). Emit the sequential chain across the listed milestones (e.g., M2 <- M1, M3 <- M2) for any milestone that does not already have an explicit `milestone_acceptance_gate` link.
5. GROUNDING REQUIREMENT: `source_text` MUST be copied verbatim from one of the supplied lines above (do NOT paraphrase or summarize).
6. If the supporting `source_text` comes from a tracked item with an ID (e.g., `ASM-01`, `DEP-01`), or mentions such an ID, set `source_item_id` to that exact ID. Otherwise leave `source_item_id` null.
7. If no milestone-to-milestone dependencies are stated or implied, return an empty `links` list.
"""


def _has_cycle(edges: Dict[str, List[str]]) -> bool:
    """Return True if the directed predecessor graph contains a cycle."""
    # 0 = unvisited, 1 = visiting, 2 = visited
    state: Dict[str, int] = {}

    def dfs(node: str) -> bool:
        st = state.get(node, 0)
        if st == 1:
            return True
        if st == 2:
            return False
        state[node] = 1
        for pred in edges.get(node, []):
            if dfs(pred):
                return True
        state[node] = 2
        return False

    for n in list(edges.keys()):
        if state.get(n, 0) == 0 and dfs(n):
            return True
    return False


def validate_schedule_dependencies(
    links: Sequence[MilestoneDependencyLink],
    valid_milestone_ids: Set[str],
    ms_order_index: Optional[Dict[str, int]] = None,
    allowed_source_texts: Optional[Sequence[str]] = None,
) -> List[str]:
    """Deterministically validate extracted milestone predecessor links.

    Checks:
      1. Both `milestone_id` and `predecessor_milestone_id` exist in `valid_milestone_ids`.
      2. No self-referencing links (`milestone_id == predecessor_milestone_id`).
      3. No forward links relative to `ms_order_index` (matching DT-06).
      4. No cycles in the resulting predecessor graph.
      5. Anti-hallucination grounding check: `source_text` must be non-empty and
         literally appear in one of `allowed_source_texts`.
    """
    findings: List[str] = []
    normalized_sources: List[str] = [
        s.strip() for s in (allowed_source_texts or []) if s and s.strip()
    ]
    graph: Dict[str, List[str]] = {}

    for i, link in enumerate(links):
        ms_id = (link.milestone_id or "").strip()
        pred_id = (link.predecessor_milestone_id or "").strip()
        src = (link.source_text or "").strip()

        if ms_id not in valid_milestone_ids:
            findings.append(f"Link[{i}]: unknown milestone_id '{ms_id}'.")
            continue
        if pred_id not in valid_milestone_ids:
            findings.append(f"Link[{i}]: unknown predecessor_milestone_id '{pred_id}'.")
            continue
        if ms_id == pred_id:
            findings.append(f"Link[{i}]: self-referencing dependency '{ms_id} -> {pred_id}'.")
            continue

        if ms_order_index is not None:
            curr_idx = ms_order_index.get(ms_id)
            pred_idx = ms_order_index.get(pred_id)
            if curr_idx is None or pred_idx is None or pred_idx >= curr_idx:
                findings.append(
                    f"Link[{i}]: forward or out-of-order dependency '{pred_id}' on '{ms_id}'."
                )
                continue

        if allowed_source_texts is not None:
            if not src:
                findings.append(
                    f"Link[{i}]: empty source_text for dependency '{pred_id}' -> '{ms_id}'."
                )
            elif not any(src in allowed for allowed in normalized_sources):
                findings.append(
                    f"Link[{i}]: ungrounded source_text not found in supplied inputs: {src!r}."
                )

        graph.setdefault(ms_id, []).append(pred_id)

    if _has_cycle(graph):
        findings.append("Extracted predecessor graph contains a cycle.")

    return findings


def _build_extraction_inputs(
    sorted_milestones: Sequence[Milestone],
    filtered_deps: Sequence[DependencyAssumptionItem],
    sow_interp: Optional[SOWInterpretationSummary],
    filtered_raid_items: Sequence[RiskAssumption],
) -> Tuple[str, List[str]]:
    """Build prompt text and the exact list of allowed grounding source strings."""
    allowed_sources: List[str] = []

    ms_lines: List[str] = []
    for idx, m in enumerate(sorted_milestones):
        deps = [d.strip() for d in (m.key_dependencies or []) if d and d.strip()]
        cpas = [c.strip() for c in (m.critical_path_assumptions or []) if c and c.strip()]
        allowed_sources.extend(deps)
        allowed_sources.extend(cpas)
        ms_lines.append(
            f"{idx + 1}. {m.id}: {m.description}\n"
            f"   key_dependencies: {deps}\n"
            f"   critical_path_assumptions: {cpas}"
        )
    milestones_block = "\n".join(ms_lines) if ms_lines else "None"

    dep_lines: List[str] = []
    for dep in filtered_deps:
        desc = (dep.description or "").strip()
        if desc:
            allowed_sources.append(desc)
            dep_lines.append(f"- {dep.id}: {desc}")
    deps_block = "\n".join(dep_lines) if dep_lines else "None"

    sow_lines: List[str] = []
    if sow_interp:
        for text in list(sow_interp.assumptions or []) + list(sow_interp.dependencies or []):
            t = (text or "").strip()
            if t:
                allowed_sources.append(t)
                sow_lines.append(f"- {t}")
    sow_interp_block = "\n".join(sow_lines) if sow_lines else "None"

    raid_lines: List[str] = []
    for r in filtered_raid_items:
        desc = (r.description or "").strip()
        if desc:
            allowed_sources.append(desc)
            rid = getattr(r, "id", "") or "RAID"
            raid_lines.append(f"- {rid}: {desc}")
    raid_block = "\n".join(raid_lines) if raid_lines else "None"

    prompt = DEPENDENCY_PROMPT_TEMPLATE.format(
        milestones_block=milestones_block,
        deps_block=deps_block,
        sow_interp_block=sow_interp_block,
        raid_block=raid_block,
    )
    return prompt, allowed_sources


def extract_schedule_dependencies_llm(
    sorted_milestones: Sequence[Milestone],
    filtered_deps: Sequence[DependencyAssumptionItem],
    sow_interp: Optional[SOWInterpretationSummary],
    filtered_raid_items: Sequence[RiskAssumption],
    llm_client: Optional[ILLMClient],
) -> Optional[ScheduleDependencyExtraction]:
    """Run single-pass LLM dependency extraction with deterministic validation.

    Returns a validated `ScheduleDependencyExtraction` on success, or `None` when
    no capable `llm_client` is provided, the call fails, or validation reports findings
    (signaling the caller to fall back to deterministic regex extraction).
    """
    if llm_client is None or not hasattr(llm_client, "generate_structured"):
        return None
    if len(sorted_milestones) <= 1:
        return None

    prompt, allowed_sources = _build_extraction_inputs(
        sorted_milestones=sorted_milestones,
        filtered_deps=filtered_deps,
        sow_interp=sow_interp,
        filtered_raid_items=filtered_raid_items,
    )
    if not allowed_sources:
        return None

    valid_ids = {m.id for m in sorted_milestones}
    ms_order_index = {m.id: i for i, m in enumerate(sorted_milestones)}

    try:
        logger.info("Executing LLM dependency extraction for %d milestones...", len(sorted_milestones))
        result = llm_client.generate_structured(
            prompt=prompt,
            schema=ScheduleDependencyExtraction,
            system_prompt=DEPENDENCY_SYSTEM_PROMPT,
        )
        if not isinstance(result, ScheduleDependencyExtraction):
            logger.warning(
                "Schedule dependency LLM output returned unexpected type %s; falling back to regex.",
                type(result).__name__,
            )
            return None

        findings = validate_schedule_dependencies(
            links=result.links,
            valid_milestone_ids=valid_ids,
            ms_order_index=ms_order_index,
            allowed_source_texts=allowed_sources,
        )
        if findings:
            logger.warning(
                "Schedule dependency LLM output failed validation (%s); falling back to regex.",
                findings,
            )
            return None

        logger.info(
            "Schedule dependency LLM extraction succeeded with %d validated link(s).",
            len(result.links),
        )
        return result
    except Exception as exc:
        logger.warning(
            "Error during Schedule dependency LLM extraction: %s. Falling back to regex.",
            exc,
        )
        return None


def infer_source_item_id(link: MilestoneDependencyLink) -> str:
    """Resolve the display source ID for a sequential-gate assumption note."""
    if link.source_item_id and link.source_item_id.strip():
        return link.source_item_id.strip()
    id_match = re.search(r"\b(ASM-\d+|DEP-\d+|RSK-\d+|ISS-\d+)\b", link.source_text or "")
    if id_match:
        return id_match.group(1)
    return "SOW"
