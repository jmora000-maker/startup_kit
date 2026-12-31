"""Builder for the Scope Baseline document model (HTL-108)."""

import logging
from typing import List, Optional
from src.config import config
from src.core.interfaces import ILLMClient
from src.core.models import StartupKitBaseline
from src.generators.scope_baseline.models import (
    ScopeBaselineDocument,
    ScopeBaselineCritiqueError,
    ScopeBaselineCritiqueFinding,
    ScopeBaselineTable5Extraction,
)
from src.generators.scope_baseline.templates import (
    resolve_contract_variant,
    build_table1_summary_rows,
    build_table2_change_matrix_rows,
    build_table3_decision_rules_rows,
    build_table4_classification_guide_rows,
    build_table5_fallback_examples,
)
from src.generators.scope_baseline.validator import (
    NONE_SPECIFIED_SENTINEL,
    critique_deterministic_tables,
    critique_scope_baseline_document,
    critique_table5_examples,
    format_scope_baseline_escalation_notes,
)

logger = logging.getLogger(__name__)

TABLE5_SYSTEM_PROMPT = """You are an expert PMO Delivery Consultant drafting Section 5 ("Practical Example Decisions") of a project Scope Baseline document.
Your job is to generate exactly 4 realistic, hypothetical decision scenarios grounded strictly in the project's real scope boundary, deliverables, exclusions, and commercial structure."""

COMMERCIAL_FRAMING_RULES = {
    "Fixed Bid": (
        "Frame resolutions around fixed deliverable acceptance, milestone sign-offs, "
        "zero unauthorized budget variance, and formal Change Orders. Never mention "
        "hourly caps, timesheet tracking, or NTE burn."
    ),
    "Time and Materials": (
        "Frame resolutions around work package prioritization, authorized weekly capacity, "
        "effort burn rates, and NTE ceiling governance. Never claim deliverables are "
        "fixed-price milestones."
    ),
    "Programmatic": (
        "Frame resolutions around flat weekly retainer fees, weekly team capacity ceiling, "
        "per-sprint backlog reprioritization (no Change Order required), and client "
        "maintaining a sufficient buffer of ready backlog."
    ),
}

TABLE5_PROMPT_TEMPLATE = """Generate exactly 4 realistic, hypothetical decision scenarios that illustrate how the established scope baseline rules apply during delivery.

GROUNDING FACTS (DO NOT CONTRADICT OR INVENT NEW CONTRACTUAL SCOPE):
- Project Name: {project_name}
- Client Name: {client_name}
- Commercial Structure: {contract_variant}
- Governance Tier: {governance_tier}
- Delivery Model: {delivery_model}
- Problem Statement: {problem_statement}
- Delivery Objectives: {delivery_objectives}
- Authorized Scope: {high_level_scope}
- Target Platforms / Environments: {platform_commitments}
- Key Deliverables: {deliverables_summary}
- Stated Exclusions & Out-of-Scope: {exclusions_summary}
- Key Dependencies & Client Obligations: {dependencies_summary}
- Customer Obligations: {customer_obligations_summary}
- Commercial Guardrails & Change Triggers: {commercial_guardrails_summary}

RULES:
1. Generate EXACTLY ONE example for each of the following 4 classifications:
   - Clarification: Minor ambiguity, format adjustment, or design refinement within an authorized deliverable that requires no schedule or budget variance.
   - Reprioritization: Request to swap, reorder, or defer work items of equivalent complexity within the authorized scope envelope without altering overall price or milestone delivery dates.
   - Expansion: Request for new functionality, unsupported platforms, or features outside the authorized scope, requiring a formal Change Order (Fixed Bid), Work Authorization / NTE ceiling increase (Time & Materials), or Formal Scope Change / Retainer Amendment (Programmatic).
   - Dependency Impact: Client delay or external blocker to a stated dependency, triggering contractual Schedule Relief protocols or standby procedures.
2. ROLE-ATTRIBUTION GOVERNANCE (HTL-114):
   - In-Envelope Scenarios (Clarification, Reprioritization): Talent PM leads the resolution and trade-offs (for Programmatic, Product Manager leads Clarification and Client PO leads Reprioritization), with Delivery Manager supporting as needed and PMO Lead informed.
   - Out-of-Envelope Scenarios (Expansion, Dependency Impact): Talent PM triggers/identifies the event or blocker and pivots/halts work (Product Manager for Programmatic), then routes to Delivery Manager and PMO Lead to draft a Change Order, SOW Amendment, or Schedule Relief.
3. GROUNDING & ANTI-BOILERPLATE REQUIREMENT:
   - When grounding facts above are available (not "None specified"), EACH scenario's scenario_description MUST cite at least 1-2 concrete project entities (deliverable IDs/names, dependency IDs, exclusions, or platform/tool names).
   - Across the 4 scenarios collectively, reference at least 2-3 DISTINCT project entities — do not reuse the same deliverable or dependency in every row.
   - Do NOT copy the Rule 1-4 archetype wording verbatim into analysis or resolution_and_governance; explain specifically how this project's actual boundaries and governance tier apply.
   - When grounding fields are genuinely "None specified", keep the scenario honestly generic rather than inventing fictitious deliverable IDs, tools, or system names. Do NOT use generic placeholder text (e.g., 'System X', 'Feature Y').
4. COMMERCIAL FRAMING CONSISTENCY ({contract_variant}):
   - {commercial_framing_rule}
5. Each scenario must include:
   - classification: "Clarification" | "Reprioritization" | "Expansion" | "Dependency Impact"
   - scenario_description: Concrete, realistic narrative vignette.
   - analysis: Detailed evaluation of why this scenario fits this classification against the project's baseline boundaries.
   - resolution_and_governance: Specific operational, approval, and commercial resolution strictly framed for {contract_variant} following the role-attribution rules.
"""


def _format_context_summary(items: list, default: str = NONE_SPECIFIED_SENTINEL) -> str:
    clean = [str(x).strip() for x in items if str(x).strip() and not str(x).startswith("[CONFIRMATION")]
    return "; ".join(clean) if clean else default


def _format_deliverable_for_prompt(deliverable) -> str:
    deliv_id = (deliverable.id or "").strip()
    name = (deliverable.name or "").strip()
    desc = (deliverable.description or "").strip()
    if desc and desc.lower() != name.lower():
        return f"{deliv_id}: {name} — {desc}" if deliv_id else f"{name} — {desc}"
    return f"{deliv_id}: {name}" if deliv_id else name


def _format_dependency_for_prompt(dep) -> str:
    dep_id = (dep.id or "").strip()
    dep_type = (dep.type or "Dependency").strip()
    desc = (dep.description or "").strip()
    parts = [f"{dep_id} ({dep_type}): {desc}" if dep_id else f"({dep_type}): {desc}"]
    owner = (dep.owner or "").strip()
    if owner and not owner.startswith("["):
        parts.append(f"owner={owner}")
    if dep.required_validation_date:
        parts.append(f"target_date={dep.required_validation_date}")
    impact = (dep.impact_if_unmet or "").strip()
    if impact and not impact.startswith("["):
        parts.append(f"impact={impact}")
    return " | ".join(parts)


def _append_critique_feedback(
    base_prompt: str,
    findings: List[ScopeBaselineCritiqueFinding],
    attempt: int,
) -> str:
    """Append previous critique findings to the Table 5 prompt for targeted retry."""
    bullet_lines = [f"- [{f.check_id}] {f.message}" for f in findings]
    feedback_block = "\n".join(bullet_lines)
    return (
        f"{base_prompt}\n\n"
        f"CRITIQUE FEEDBACK FROM PREVIOUS ATTEMPT (Retry #{attempt} — FIX ALL ISSUES BELOW):\n"
        f"{feedback_block}\n"
        f"Regenerate all 4 examples so every critique finding above is completely resolved."
    )


def build_scope_baseline_document(
    baseline: StartupKitBaseline,
    llm_client: Optional[ILLMClient] = None,
    max_retries: Optional[int] = None,
) -> ScopeBaselineDocument:
    """Build and self-critique Scope Baseline document model from StartupKitBaseline."""
    variant = resolve_contract_variant(baseline.contract_type)
    charter = baseline.charter
    sow_int = baseline.sow_interpretation

    project_name = baseline.project_name or "Project"
    client_name = charter.client_name if charter else None
    governance_tier = baseline.governance_tier or "Partnered"
    delivery_model = charter.delivery_model if (charter and charter.delivery_model) else "Toptal Talent Team (Agile/Milestone Hybrid)"

    # Deterministic generation for Tables 1 to 4
    table1 = build_table1_summary_rows(baseline, variant)
    table2 = build_table2_change_matrix_rows(baseline, variant)
    table3 = build_table3_decision_rules_rows(baseline, variant)
    table4 = build_table4_classification_guide_rows(baseline, variant)

    # Validate Tables 1-4 FIRST: never retry deterministic code, always block + human fix
    partial_doc = ScopeBaselineDocument(
        project_name=project_name,
        client_name=client_name,
        contract_variant=variant,
        governance_tier=governance_tier,
        delivery_model=delivery_model,
        table1_summary=table1,
        table2_change_matrix=table2,
        table3_decision_rules=table3,
        table4_classification_guide=table4,
        table5_examples=[],
    )
    det_findings = critique_deterministic_tables(partial_doc, baseline=baseline)
    if det_findings:
        notes = format_scope_baseline_escalation_notes(det_findings, attempts=0)
        raise ScopeBaselineCritiqueError(det_findings, attempts=0, escalation_notes=notes)

    # Table 5: bounded self-critique retry loop when LLM client is supplied;
    # offline/no-LLM callers keep deterministic fallback for oracle/test compatibility.
    table5_examples = None
    if llm_client is not None and hasattr(llm_client, "generate_structured"):
        retries_limit = max(
            0,
            config.max_scope_baseline_retries if max_retries is None else max_retries,
        )
        problem_statement = _format_context_summary(
            [charter.problem_statement] if (charter and charter.problem_statement) else []
        )
        delivery_objectives = _format_context_summary(
            charter.delivery_objectives if charter else []
        )
        high_level_scope = _format_context_summary(charter.high_level_scope if charter else [])
        platform_commitments = _format_context_summary(sow_int.platform_environment_commitments if sow_int else [])
        deliv_list = (
            [_format_deliverable_for_prompt(d) for d in baseline.deliverables]
            if baseline.deliverables
            else (charter.key_deliverables_summary if charter else [])
        )
        deliverables_summary = _format_context_summary(deliv_list)
        excl_list = (charter.exclusions if charter else []) + (sow_int.out_of_scope_items if sow_int else [])
        exclusions_summary = _format_context_summary(excl_list)
        dep_list = (
            [_format_dependency_for_prompt(d) for d in baseline.dependencies_assumptions]
            if baseline.dependencies_assumptions
            else (sow_int.dependencies if sow_int else [])
        )
        dependencies_summary = _format_context_summary(dep_list)
        customer_obligations_summary = _format_context_summary(sow_int.customer_obligations if sow_int else [])
        guardrails = baseline.commercial_guardrails
        guardrail_items: List[str] = []
        if guardrails:
            if guardrails.approved_work_rule:
                guardrail_items.append(f"Approved work: {guardrails.approved_work_rule}")
            if guardrails.change_control_trigger:
                guardrail_items.append(f"Change trigger: {guardrails.change_control_trigger}")
        commercial_guardrails_summary = _format_context_summary(guardrail_items)
        commercial_framing_rule = COMMERCIAL_FRAMING_RULES.get(
            variant, COMMERCIAL_FRAMING_RULES["Time and Materials"]
        )

        base_prompt = TABLE5_PROMPT_TEMPLATE.format(
            project_name=project_name,
            client_name=client_name or "Client",
            contract_variant=variant,
            governance_tier=governance_tier,
            delivery_model=delivery_model,
            problem_statement=problem_statement,
            delivery_objectives=delivery_objectives,
            high_level_scope=high_level_scope,
            platform_commitments=platform_commitments,
            deliverables_summary=deliverables_summary,
            exclusions_summary=exclusions_summary,
            dependencies_summary=dependencies_summary,
            customer_obligations_summary=customer_obligations_summary,
            commercial_guardrails_summary=commercial_guardrails_summary,
            commercial_framing_rule=commercial_framing_rule,
        )

        last_findings: List[ScopeBaselineCritiqueFinding] = []
        attempts_made = 0
        for attempt in range(retries_limit + 1):
            attempts_made = attempt
            prompt = (
                base_prompt
                if attempt == 0
                else _append_critique_feedback(base_prompt, last_findings, attempt)
            )
            try:
                logger.info(
                    "Executing Scope Baseline Table 5 LLM synthesis (%s, attempt %d/%d)...",
                    variant,
                    attempt + 1,
                    retries_limit + 1,
                )
                result = llm_client.generate_structured(
                    prompt=prompt,
                    schema=ScopeBaselineTable5Extraction,
                    system_prompt=TABLE5_SYSTEM_PROMPT,
                )
                if isinstance(result, ScopeBaselineTable5Extraction) and result.examples:
                    findings = critique_table5_examples(
                        result.examples,
                        variant,
                        doc_model=partial_doc,
                        baseline=baseline,
                    )
                    if not findings:
                        table5_examples = result.examples
                        logger.info(
                            "Table 5 LLM synthesis succeeded and passed all self-critique checks (attempt %d).",
                            attempt + 1,
                        )
                        break
                    last_findings = findings
                    logger.warning(
                        "Table 5 LLM output failed self-critique (attempt %d/%d): %s",
                        attempt + 1,
                        retries_limit + 1,
                        [f.message for f in findings],
                    )
                else:
                    last_findings = [
                        ScopeBaselineCritiqueFinding(
                            check_id="BAS-02",
                            target="table5",
                            retryable=True,
                            field_path="table5_examples",
                            message="Table 5 LLM output was empty or did not match ScopeBaselineTable5Extraction schema.",
                        )
                    ]
                    logger.warning(
                        "Table 5 LLM output was empty or invalid schema (attempt %d/%d).",
                        attempt + 1,
                        retries_limit + 1,
                    )
            except Exception as exc:
                last_findings = [
                    ScopeBaselineCritiqueFinding(
                        check_id="BAS-02",
                        target="table5",
                        retryable=True,
                        field_path="table5_examples",
                        message=f"Error during Scope Baseline Table 5 LLM generation: {exc}",
                    )
                ]
                logger.warning(
                    "Error during Scope Baseline Table 5 LLM generation (attempt %d/%d): %s",
                    attempt + 1,
                    retries_limit + 1,
                    exc,
                )

        if table5_examples is None:
            notes = format_scope_baseline_escalation_notes(last_findings, attempts=attempts_made)
            raise ScopeBaselineCritiqueError(
                last_findings,
                attempts=attempts_made,
                escalation_notes=notes,
            )
    else:
        table5_examples = build_table5_fallback_examples(baseline, variant)

    doc_model = ScopeBaselineDocument(
        project_name=project_name,
        client_name=client_name,
        contract_variant=variant,
        governance_tier=governance_tier,
        delivery_model=delivery_model,
        table1_summary=table1,
        table2_change_matrix=table2,
        table3_decision_rules=table3,
        table4_classification_guide=table4,
        table5_examples=table5_examples,
    )

    final_findings = critique_scope_baseline_document(doc_model, baseline=baseline)
    if final_findings:
        notes = format_scope_baseline_escalation_notes(final_findings, attempts=0)
        raise ScopeBaselineCritiqueError(
            final_findings,
            attempts=0,
            escalation_notes=notes,
        )

    return doc_model
