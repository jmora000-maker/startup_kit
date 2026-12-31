"""Deterministic extraction templates and commercial framing rules for Scope Baseline (HTL-108)."""

import logging
import re
from typing import List, Optional
from src.core.models import StartupKitBaseline
from src.generators.scope_baseline.models import (
    ScopeBaselineSummaryRow,
    ChangeDecisionMatrixRow,
    DecisionRuleControlRow,
    ClassificationGuideRow,
    PracticalDecisionExample,
)

logger = logging.getLogger(__name__)

# HTL-114: Canonical role-assignment patterns for Scope Event Governance
# In-Envelope (Clarification, Reprioritization): Talent PM leads, Delivery Manager supports as needed
ROLE_LEAD_IN_ENVELOPE = "Talent PM leads {action} ({support} supports if needed)"
ROLE_LEAD_IN_ENVELOPE_CONCISE = "Talent PM leads {context} ({support} supports); logged in Decision Log."

# Out-of-Envelope (Expansion, Dependency Impact): Talent PM triggers, routed to DM & PMO Lead
ROLE_TRIGGER_OUT_OF_ENVELOPE = "Talent PM triggers {event}; routed to Delivery Manager and PMO Lead to {resolution}."
ROLE_TRIGGER_OUT_OF_ENVELOPE_CONCISE = "Talent PM triggers; DM & PMO Lead {action}"


def resolve_contract_variant(contract_type: Optional[str]) -> str:
    """Normalize contract_type into 'Fixed Bid', 'Time and Materials', or 'Programmatic'."""
    if not contract_type:
        logger.warning("Unset contract_type; defaulting Scope Baseline variant to 'Time and Materials'")
        return "Time and Materials"
    ct_lower = contract_type.strip().lower()
    if any(k in ct_lower for k in ("programmatic", "retainer")):
        return "Programmatic"
    if "fixed" in ct_lower:
        return "Fixed Bid"
    if any(k in ct_lower for k in ("time", "t&m", "tm", "materials", "hourly", "rate", "consumption", "capacity")):
        return "Time and Materials"
    logger.warning("Unrecognized contract_type '%s'; defaulting Scope Baseline variant to 'Time and Materials'", contract_type)
    return "Time and Materials"


def _format_bullet_list(items: List[str], default_text: str = "None stated in baseline.") -> str:
    """Format a string list into bulleted text."""
    clean = [str(x).strip() for x in items if str(x).strip() and not str(x).startswith("[CONFIRMATION")]
    if not clean:
        return default_text
    return "\n".join(f"• {item}" if not item.startswith("•") else item for item in clean)


def _is_duplicate_exclusion(candidate: str, existing_items: List[str], threshold: float = 0.55) -> bool:
    """Check if candidate exclusion substantially overlaps with an existing exclusion (HTL-122)."""
    cand_tokens = set(re.findall(r"\w{4,}", candidate.lower()))
    if not cand_tokens:
        return candidate.strip().lower() in [e.strip().lower() for e in existing_items]
    for existing in existing_items:
        ex_tokens = set(re.findall(r"\w{4,}", existing.lower()))
        if not ex_tokens:
            continue
        overlap = len(cand_tokens & ex_tokens) / len(cand_tokens | ex_tokens)
        if overlap >= threshold:
            return True
        if ("design" in cand_tokens or "visual" in cand_tokens) and ("design" in ex_tokens or "visual" in ex_tokens):
            return True
        if ("submission" in cand_tokens or "release" in cand_tokens) and ("submission" in ex_tokens or "release" in ex_tokens) and "client" in cand_tokens and "client" in ex_tokens:
            return True
    return False


def build_table1_summary_rows(baseline: StartupKitBaseline, variant: str) -> List[ScopeBaselineSummaryRow]:
    """Build the 6 rows for Table 1: Scope Baseline Summary."""
    charter = baseline.charter
    sow_int = baseline.sow_interpretation
    is_fixed = variant == "Fixed Bid"
    is_prog = variant == "Programmatic"

    # Row 1: Engagement Objective & Purpose
    purpose_parts = []
    if charter and charter.project_purpose and not charter.project_purpose.startswith("[CONFIRMATION"):
        purpose_parts.append(charter.project_purpose)
    if charter and charter.problem_statement and not charter.problem_statement.startswith("[CONFIRMATION"):
        purpose_parts.append(f"Problem Solved: {charter.problem_statement}")
    if charter and charter.delivery_objectives:
        purpose_parts.append("Key Objectives:\n" + _format_bullet_list(charter.delivery_objectives))
    auth_r1 = "\n\n".join(purpose_parts) if purpose_parts else "Authorized project delivery objectives as defined in the project charter and baseline."

    raw_exclusions = []
    if charter and charter.exclusions:
        raw_exclusions.extend(charter.exclusions)
    if sow_int and sow_int.out_of_scope_items:
        raw_exclusions.extend(sow_int.out_of_scope_items)

    deduped_excl: List[str] = []
    for item in raw_exclusions:
        cleaned = item.strip().rstrip(".")
        if not cleaned or cleaned == "[CONFIRMATION REQUIRED]":
            continue
        if not _is_duplicate_exclusion(cleaned, deduped_excl, threshold=0.55):
            deduped_excl.append(cleaned)
    excl_parts = deduped_excl
    excl_r1 = _format_bullet_list(excl_parts, default_text="Any strategic initiatives, uncontracted transformation work, or activities outside stated project objectives.")

    # Row 2: Application Scope & Boundary
    app_scope = []
    if charter and charter.high_level_scope:
        app_scope.extend(charter.high_level_scope)
    if sow_int and sow_int.platform_environment_commitments:
        app_scope.extend(sow_int.platform_environment_commitments)
    auth_r2 = _format_bullet_list(app_scope, default_text="Core application features, technical pipelines, and contracted platforms specified in the SOW.")
    excl_r2 = _format_bullet_list(
        [x for x in excl_parts if any(k in x.lower() for k in ("platform", "system", "environment", "infra", "app", "integration", "migration"))] or
        ["Third-party systems, unlisted external APIs, legacy platform remediation, or uncontracted target environments."],
        default_text="Third-party system modifications and uncontracted technical environments."
    )

    # Row 3: Authorized Deliverables & Work Streams
    deliv_items = []
    if baseline.deliverables:
        for d in baseline.deliverables:
            desc = f" ({d.description})" if d.description and not d.description.startswith("[CONFIRMATION") else ""
            deliv_items.append(f"{d.id}: {d.name}{desc}")
    elif charter and charter.key_deliverables_summary:
        deliv_items.extend(charter.key_deliverables_summary)
    auth_r3 = _format_bullet_list(deliv_items, default_text="Formally contracted project deliverables and milestone gates.")
    if is_fixed:
        excl_r3 = (
            "Uncontracted features, ancillary documentation not specified in deliverable acceptance criteria, and post-delivery custom enhancements without an approved Change Order."
        )
    elif is_prog:
        excl_r3 = (
            "Requests exceeding contracted weekly team capacity ceiling or unprioritized backlog items outside active sprint commitments."
        )
    else:
        excl_r3 = (
            "Requests exceeding approved weekly capacity allocations or unapproved work packages outside active work authorizations."
        )

    # Row 4: Delivery Model & Service Boundaries (Neutral framing)
    delivery_model_str = charter.delivery_model if (charter and charter.delivery_model) else ("Toptal Talent Team (Agile Sprints)" if is_prog else "Toptal Talent Team (Agile/Milestone Hybrid)")
    if is_fixed:
        auth_r4 = (
            f"Delivery structured under {delivery_model_str}. Team execution is bounded strictly to the contracted milestone "
            "deliverables and formal acceptance review windows. Services include delivery execution, milestone reporting, and structured handoffs."
        )
        excl_r4 = (
            "Ongoing operational production support, uncontracted continuous consulting, ad-hoc organizational change management, "
            "and out-of-scope architectural investigations not tied to milestone acceptance."
        )
    elif is_prog:
        auth_r4 = (
            f"Delivery structured under {delivery_model_str}. Team execution is governed by agile sprint cadences and prioritized sprint "
            "backlog commitments within contracted weekly capacity allocations. Services include sprint planning, backlog delivery, continuous engineering, and sprint demo acceptance."
        )
        excl_r4 = (
            "Ongoing on-call production support, ad-hoc scope expansion outside sprint grooming, "
            "and team effort exceeding agreed weekly capacity allocations."
        )
    else:
        auth_r4 = (
            f"Delivery structured under {delivery_model_str}. Team effort is governed by agreed work package prioritization and authorized "
            "weekly capacity allocations. Services encompass contracted technical execution, structured advisory/assessment, and delivery coordination."
        )
        excl_r4 = (
            "Ongoing on-call production operations, unapproved staffing additions, off-hours support outside authorized burn envelopes, "
            "and delivery efforts exceeding agreed Not-to-Exceed (NTE) thresholds."
        )

    # Row 5: Operating Assumptions & Dependencies
    dep_items = []
    if baseline.dependencies_assumptions:
        for item in baseline.dependencies_assumptions:
            impact = f" [Impact: {item.impact_if_unmet}]" if item.impact_if_unmet else ""
            dep_items.append(f"{item.id} ({item.type}): {item.description}{impact}")
    elif sow_int and sow_int.dependencies:
        dep_items.extend(sow_int.dependencies)
    if sow_int and sow_int.customer_obligations:
        for cob in sow_int.customer_obligations:
            dep_items.append(f"Client Obligation: {cob}")
    auth_r5 = _format_bullet_list(dep_items, default_text="Timely client reviews, environment provisioning, credential access, and designated stakeholder approvals.")
    excl_r5 = (
        "Absorbing project delays caused by unfulfilled client prerequisites or third-party blockers without schedule or commercial adjustment."
    )

    # Row 6: Commercial Controls & Governance
    guardrails = baseline.commercial_guardrails
    gov_tier = baseline.governance_tier or "Partnered"
    if is_fixed:
        approved_rule = guardrails.approved_work_rule if guardrails else "Only authorized project scope and approved Change Orders are authorized for execution."
        change_trigger = guardrails.change_control_trigger if guardrails else "Material scope shift, timeline variance beyond agreed threshold, or deliverable criteria alteration."
        auth_r6 = (
            f"Governance Tier: {gov_tier}. {approved_rule} Billing is tied directly to formal deliverable and milestone acceptance. "
            f"Change trigger: {change_trigger}."
        )
        excl_r6 = (
            "Unapproved work-at-risk, verbal scope changes, informal requirement additions, or work performed without a countersigned Change Order."
        )
    elif is_prog:
        approved_rule = (
            guardrails.approved_work_rule
            if (guardrails and guardrails.approved_work_rule and "timesheet" not in guardrails.approved_work_rule.lower())
            else "Only prioritized backlog items within contracted weekly team capacity are authorized for sprint execution."
        )
        default_cg_trigger = type(guardrails).model_fields["change_control_trigger"].default if guardrails else ""
        change_trigger = (
            guardrails.change_control_trigger
            if (
                guardrails
                and guardrails.change_control_trigger
                and guardrails.change_control_trigger.strip() != default_cg_trigger
                and "NTE" not in guardrails.change_control_trigger
                and "burn" not in guardrails.change_control_trigger.lower()
                and "budget variance" not in guardrails.change_control_trigger.lower()
            )
            else "Scope shift requiring team composition or capacity adjustment, or roadmap redirection exceeding current velocity"
        )
        auth_r6 = (
            f"Governance Tier: {gov_tier}. {approved_rule} Invoicing is based on contracted flat weekly retainer fees per active sprint cycle. "
            f"Change trigger: {change_trigger}."
        )
        excl_r6 = (
            "Unapproved team capacity expansion, unreviewed backlog work-at-risk, or delivery commitments outside the contracted agile retainer without an approved SOW Amendment."
        )
    else:
        approved_rule = guardrails.approved_work_rule if guardrails else "Only authorized work packages and prioritized tasks within agreed weekly effort caps are authorized for execution."
        change_trigger = guardrails.change_control_trigger if guardrails else "Burn rate exceeding authorized weekly cap or scope addition requiring NTE increase."
        auth_r6 = (
            f"Governance Tier: {gov_tier}. {approved_rule} Billing is based on approved timesheets and authorized effort burn. "
            f"Change trigger: {change_trigger}."
        )
        excl_r6 = (
            "Effort burn exceeding contractual NTE ceiling, work on unauthorized tasks or out-of-scope work packages, or unbudgeted staffing additions without written approval."
        )

    return [
        ScopeBaselineSummaryRow(
            dimension="Engagement Objective & Purpose",
            authorized_work=auth_r1,
            excluded_scope=excl_r1,
        ),
        ScopeBaselineSummaryRow(
            dimension="Application Scope & Boundary",
            authorized_work=auth_r2,
            excluded_scope=excl_r2,
        ),
        ScopeBaselineSummaryRow(
            dimension="Authorized Deliverables & Work Streams",
            authorized_work=auth_r3,
            excluded_scope=excl_r3,
        ),
        ScopeBaselineSummaryRow(
            dimension="Delivery Model & Service Boundaries",
            authorized_work=auth_r4,
            excluded_scope=excl_r4,
        ),
        ScopeBaselineSummaryRow(
            dimension="Operating Assumptions & Dependencies",
            authorized_work=auth_r5,
            excluded_scope=excl_r5,
        ),
        ScopeBaselineSummaryRow(
            dimension="Commercial Controls & Governance",
            authorized_work=auth_r6,
            excluded_scope=excl_r6,
        ),
    ]


def build_table2_change_matrix_rows(baseline: StartupKitBaseline, variant: str) -> List[ChangeDecisionMatrixRow]:
    """Build the 4 rows for Table 2: Change Decision Matrix."""
    if variant == "Fixed Bid":
        return [
            ChangeDecisionMatrixRow(
                classification="Clarification",
                trigger_condition="Minor requirement interpretation or design refinement within an authorized deliverable that does not affect cost, acceptance criteria, or milestone dates.",
                governance_action=f"{ROLE_LEAD_IN_ENVELOPE.format(action='resolution and logs in Project Decision Log', support='Delivery Manager')}; aligned with Client Lead in weekly cadence.",
                commercial_impact="Zero commercial impact. Delivered within existing fixed-fee milestone price.",
            ),
            ChangeDecisionMatrixRow(
                classification="Reprioritization",
                trigger_condition="Client requests adjusting the sequence of work packages or swapping an equivalent feature within an in-progress deliverable without increasing total effort or altering milestone acceptance dates.",
                governance_action=f"{ROLE_LEAD_IN_ENVELOPE.format(action='trade-off evaluation with Client Lead', support='Delivery Manager')}; documented in Decision Log with written client concurrence.",
                commercial_impact="Neutral budget impact. Milestone delivery schedule and total fixed price remain unchanged.",
            ),
            ChangeDecisionMatrixRow(
                classification="Expansion",
                trigger_condition="Client requests new functional scope, additional environments, or material modification to contracted deliverable acceptance criteria.",
                governance_action=ROLE_TRIGGER_OUT_OF_ENVELOPE.format(
                    event="event and halts execution on requested item",
                    resolution="draft formal Change Order with revised pricing and timeline for executive sign-off",
                ),
                commercial_impact="Material commercial impact. Requires formal Change Order adjusting total fixed contract fee and milestone schedule.",
            ),
            ChangeDecisionMatrixRow(
                classification="Dependency Impact",
                trigger_condition="Client prerequisite delay (e.g., environment access, stakeholder review sign-off, or external API provision) exceeds contractual turnaround window.",
                governance_action=ROLE_TRIGGER_OUT_OF_ENVELOPE.format(
                    event="blocker notification and pivots team",
                    resolution="initiate contractual Schedule Relief and adjust milestone dates",
                ),
                commercial_impact="Schedule baseline extended by equivalent delay duration. If standby effort is incurred, commercial adjustment or stand-down protocol is enacted.",
            ),
        ]
    elif variant == "Programmatic":
        return [
            ChangeDecisionMatrixRow(
                classification="Clarification",
                trigger_condition="Interpretation of requirements, acceptance criteria detailing, or sprint task specifications within active backlog workstreams.",
                governance_action="Product Manager leads resolution with Client Product Owner (Delivery Manager supports if needed); logged in Project Decision Log.",
                commercial_impact="Zero commercial impact. Delivered within agreed weekly team capacity.",
            ),
            ChangeDecisionMatrixRow(
                classification="Reprioritization",
                trigger_condition="Client Product Owner directs adjusting sprint backlog priorities, resequencing user stories, or swapping backlog items for upcoming sprints.",
                governance_action="Client Product Owner leads and decides backlog trade-offs; Product Manager facilitates and confirms capacity within weekly envelope; zero Change Order required.",
                commercial_impact="Zero budget impact. Consumes standard flat weekly fee; sprint backlog rebalanced without Change Order.",
            ),
            ChangeDecisionMatrixRow(
                classification="Expansion",
                trigger_condition="Client requests functional scope exceeding weekly team capacity ceiling or introducing workstreams outside agreed product roadmap.",
                governance_action="Product Manager triggers event; routed to Delivery Manager and PMO Lead to evaluate capacity expansion, additional squads, or SOW Amendment.",
                commercial_impact="Material commercial impact. Requires SOW Amendment or added team capacity allocation with adjusted weekly retainer fee.",
            ),
            ChangeDecisionMatrixRow(
                classification="Dependency Impact",
                trigger_condition="Client fails to maintain a sufficient buffer of Definition-of-Ready backlog per the agreed cadence or delays critical dependency inputs, risking team idle time.",
                governance_action="Product Manager triggers blocker and pivots team to secondary backlog tasks; routed to Delivery Manager and PMO Lead to align client on stand-down or capacity throttle.",
                commercial_impact="Capacity redirected to protect sprint velocity; unblocked backlog required to prevent team stand-down or commercial adjustment.",
            ),
        ]
    else:
        return [
            ChangeDecisionMatrixRow(
                classification="Clarification",
                trigger_condition="Interpretation of requirements, methodology refinement, or operational detailing within authorized work packages that fits within standard weekly capacity.",
                governance_action=f"{ROLE_LEAD_IN_ENVELOPE.format(action='task clarification with Client Lead', support='Delivery Manager')}; aligned in regular delivery cadence without formal escalation.",
                commercial_impact="Zero commercial impact. Consumes standard authorized weekly hourly capacity.",
            ),
            ChangeDecisionMatrixRow(
                classification="Reprioritization",
                trigger_condition="Client directs shifting team focus to higher-priority work packages or deferring scheduled tasks within the authorized delivery cycle.",
                governance_action="Talent PM leads task resequencing with Client Lead (Delivery Manager confirms capacity/burn alignment if needed); logged in Decision Log.",
                commercial_impact="Budget neutral within authorized capacity envelope; consumes standard weekly hours without NTE variance.",
            ),
            ChangeDecisionMatrixRow(
                classification="Expansion",
                trigger_condition="Client requests additional work streams, expanded project scope, or staffing additions that will exhaust the current NTE budget ceiling.",
                governance_action=ROLE_TRIGGER_OUT_OF_ENVELOPE.format(
                    event="event",
                    resolution="forecast impact and initiate Work Authorization / NTE ceiling increase request for client executive approval",
                ),
                commercial_impact="Material commercial impact. Requires authorized increase to total NTE fee ceiling or extended billing authorization.",
            ),
            ChangeDecisionMatrixRow(
                classification="Dependency Impact",
                trigger_condition="Client dependency, data provision delay, or access blocker impedes active delivery tasks, risking inefficient team burn.",
                governance_action=ROLE_TRIGGER_OUT_OF_ENVELOPE.format(
                    event="blocker and pivots team to unblocked tasks",
                    resolution="issue blocker escalation and enact standby or capacity throttling if needed",
                ),
                commercial_impact="Hours burn redirected to secondary productive tasks to protect investment; schedule timeline adjusted without unapproved budget burn.",
            ),
        ]


def build_table3_decision_rules_rows(baseline: StartupKitBaseline, variant: str) -> List[DecisionRuleControlRow]:
    """Build the 5 rows for Table 3: Decision Rules & Commercial Controls."""
    if variant == "Fixed Bid":
        return [
            DecisionRuleControlRow(
                control_dimension="Deliverable Boundary",
                governing_rule="Work is strictly gated by the formal deliverable acceptance criteria documented in the SOW.",
                boundary_violation_trigger="Request for features, documentation formats, or integrations not specified in signed acceptance criteria.",
                commercial_control_route="Execution rejected or routed through formal Change Order process with explicit fee adjustment.",
            ),
            DecisionRuleControlRow(
                control_dimension="Domain & Application Scope",
                governing_rule="Development and configuration are restricted to the explicitly listed platforms, systems, and APIs.",
                boundary_violation_trigger="Requests to integrate unlisted legacy systems, build on unsupported clouds, or support external platforms.",
                commercial_control_route="Talent PM halts out-of-scope work; Delivery Manager and PMO Lead issue Scope Notice and route formal Change Order.",
            ),
            DecisionRuleControlRow(
                control_dimension="Service Depth & Delivery Boundaries",
                governing_rule="Services are bounded to milestone-driven design and build activities within the contracted delivery model.",
                boundary_violation_trigger="Requests for ongoing production on-call support, continuous operational maintenance, or general advisory.",
                commercial_control_route="PMO Lead clarifies delivery model boundary and directs client to separate Managed Services or T&M advisory agreement.",
            ),
            DecisionRuleControlRow(
                control_dimension="Effort Burn & NTE Ceilings",
                governing_rule="Milestone price is fixed; delivery team manages internal effort variance to meet agreed milestone dates.",
                boundary_violation_trigger="Internal effort overrun or unauthorized work-at-risk performed without written PMO Lead approval.",
                commercial_control_route="Zero billing variance passed to client; internal review required for team velocity and scope containment.",
            ),
            DecisionRuleControlRow(
                control_dimension="Core Dependency Health",
                governing_rule="Client must provide environments, access credentials, and review feedback within agreed contractual SLA windows.",
                boundary_violation_trigger="Client dependency remains unmet past its agreed validation date or contractual turnaround window.",
                commercial_control_route="Talent PM triggers blocker; Delivery Manager and PMO Lead issue Dependency Delay Notice and extend downstream milestone dates.",
            ),
        ]
    elif variant == "Programmatic":
        return [
            DecisionRuleControlRow(
                control_dimension="Deliverable Boundary",
                governing_rule="Work items are defined fresh per sprint backlog in accordance with agreed product roadmap priorities.",
                boundary_violation_trigger="Introduction of unvetted epics or out-of-roadmap capabilities without prior sprint backlog refinement.",
                commercial_control_route="Product Manager pauses story intake; aligns with Client PO on roadmap sequencing in upcoming sprint refinement.",
            ),
            DecisionRuleControlRow(
                control_dimension="Domain & Application Scope",
                governing_rule="Delivery focuses on agreed product roadmaps, sprint backlogs, and designated target repositories.",
                boundary_violation_trigger="Introduction of workstreams or external domains outside agreed product roadmap boundaries.",
                commercial_control_route="Product Manager triggers scope review; Delivery Manager and PMO Lead align with client on backlog trade-offs or team expansion.",
            ),
            DecisionRuleControlRow(
                control_dimension="Service Depth & Delivery Boundaries",
                governing_rule="Sprint velocity is bounded by the named weekly team capacity ceiling (hours per role).",
                boundary_violation_trigger="Backlog demand consistently exceeding authorized weekly team capacity allocations.",
                commercial_control_route="Product Manager and Client PO adjust sprint commitments; Delivery Manager scopes additional team capacity if sustained.",
            ),
            DecisionRuleControlRow(
                control_dimension="Effort Burn & NTE Ceilings",
                governing_rule="Flat weekly fee applies; weekly team capacity serves as the not-to-exceed operational ceiling.",
                boundary_violation_trigger="Sprint effort reaching weekly capacity ceiling or unapproved overtime requested.",
                commercial_control_route="Product Manager caps sprint output within weekly capacity envelope; PMO Lead ensures zero unapproved fee variance.",
            ),
            DecisionRuleControlRow(
                control_dimension="Core Dependency Health",
                governing_rule="Client PO maintains a continuously-ready backlog of Definition-of-Ready stories and timely reviews.",
                boundary_violation_trigger="Ready backlog falls below the agreed buffer or client dependency delays block active sprint execution.",
                commercial_control_route="Product Manager pivots team; Delivery Manager and PMO Lead issue dependency notice and initiate stand-down if blocker persists beyond agreed turnaround window.",
            ),
        ]
    else:
        raw_escalation = (
            (baseline.commercial_guardrails.escalation_threshold or "").strip()
            if baseline.commercial_guardrails
            else ""
        )
        tm_escalation = (
            raw_escalation
            if (raw_escalation and not raw_escalation.startswith("[CONFIRMATION"))
            else "Burn rate exceeds authorized weekly allocation or total project spend approaches the contractual NTE ceiling."
        )
        return [
            DecisionRuleControlRow(
                control_dimension="Deliverable Boundary",
                governing_rule="Work is guided by prioritized deliverable plans and authorized work packages aligned with overall SOW objectives.",
                boundary_violation_trigger="Direction to execute tasks that do not align with SOW objectives or lack documented client acceptance criteria.",
                commercial_control_route="Talent PM pauses task execution until Client Lead clarifies criteria and priority.",
            ),
            DecisionRuleControlRow(
                control_dimension="Domain & Application Scope",
                governing_rule="Activities focus on contracted target architectures, source repositories, and deployment environments.",
                boundary_violation_trigger="Introduction of complex out-of-scope technology stacks that dilute delivery capacity or derail scheduled milestones.",
                commercial_control_route="Talent PM triggers scope review; Delivery Manager and PMO Lead assess capacity impact and align with client on trade-offs or NTE increase.",
            ),
            DecisionRuleControlRow(
                control_dimension="Service Depth & Delivery Boundaries",
                governing_rule="Team provides technical execution, domain assessment, and delivery advisory within authorized weekly capacity.",
                boundary_violation_trigger="Requests for round-the-clock incident management or unbudgeted off-hours standby.",
                commercial_control_route="Delivery Manager enforces standard working hours policy and proposes formal on-call rate structure if required.",
            ),
            DecisionRuleControlRow(
                control_dimension="Effort Burn & NTE Ceilings",
                governing_rule="Weekly hours are capped at contracted allocations; total spend is strictly bounded by contractual NTE ceiling.",
                boundary_violation_trigger=tm_escalation,
                commercial_control_route="PMO Lead delivers periodic burn forecast and submits formal NTE Increase Amendment prior to budget exhaustion.",
            ),
            DecisionRuleControlRow(
                control_dimension="Core Dependency Health",
                governing_rule="Team requires timely unblocking and environment availability to maintain productive delivery progress and burn efficiency.",
                boundary_violation_trigger="External blocker halts active delivery tasks with no immediate secondary work packages available.",
                commercial_control_route="Talent PM pivots team to unblocked work; Delivery Manager and PMO Lead initiate stand-down or capacity throttle if blocker persists beyond agreed turnaround window.",
            ),
        ]


def build_table4_classification_guide_rows(baseline: StartupKitBaseline, variant: str) -> List[ClassificationGuideRow]:
    """Build the 4 rows for Table 4: Scope Classification Guide."""
    if variant == "Fixed Bid":
        return [
            ClassificationGuideRow(
                classification="Clarification",
                operational_characteristics="Refining acceptance criteria, UI/UX details, or technical design within an authorized deliverable.",
                budget_milestone_impact="No cost impact ($0); milestone schedule unchanged.",
                approval_pathway="Talent PM leads (DM supports if needed); logged in Decision Log.",
            ),
            ClassificationGuideRow(
                classification="Reprioritization",
                operational_characteristics="Swapping equivalent complexity work packages or reordering tasks within a deliverable.",
                budget_milestone_impact="Budget neutral; milestone delivery dates unchanged.",
                approval_pathway=ROLE_LEAD_IN_ENVELOPE_CONCISE.format(context="with Client", support="DM"),
            ),
            ClassificationGuideRow(
                classification="Expansion",
                operational_characteristics="Adding new functional modules, third-party integrations, or expanding deliverable boundaries.",
                budget_milestone_impact="Increases fixed contract price and/or extends timeline.",
                approval_pathway=ROLE_TRIGGER_OUT_OF_ENVELOPE_CONCISE.format(action="route Change Order for client sign-off."),
            ),
            ClassificationGuideRow(
                classification="Dependency Impact",
                operational_characteristics="Client review turnaround delays, delayed credentials, or late client-owned prerequisites.",
                budget_milestone_impact="Schedule extended day-for-day; potential standby fee.",
                approval_pathway=ROLE_TRIGGER_OUT_OF_ENVELOPE_CONCISE.format(action="execute Schedule Relief / Change Order."),
            ),
        ]
    elif variant == "Programmatic":
        return [
            ClassificationGuideRow(
                classification="Clarification",
                operational_characteristics="Refining user story acceptance criteria or technical specifications in active sprint backlog.",
                budget_milestone_impact="Consumes planned weekly capacity; zero change to flat weekly fee.",
                approval_pathway="Product Manager leads (DM supports if needed); logged in Decision Log.",
            ),
            ClassificationGuideRow(
                classification="Reprioritization",
                operational_characteristics="Client PO reprioritizes backlog, swaps stories, or resequences sprint goals.",
                budget_milestone_impact="Zero budget impact; resolved within weekly capacity without Change Order.",
                approval_pathway="Client PO decides; Product Manager confirms capacity; zero CO required.",
            ),
            ClassificationGuideRow(
                classification="Expansion",
                operational_characteristics="Scope exceeds weekly team capacity or falls outside agreed product roadmap.",
                budget_milestone_impact="Requires SOW Amendment or additional weekly team capacity fee.",
                approval_pathway="Product Manager triggers; DM & PMO Lead route team expansion / SOW update.",
            ),
            ClassificationGuideRow(
                classification="Dependency Impact",
                operational_characteristics="Client fails to maintain a sufficient ready backlog or delays prerequisites.",
                budget_milestone_impact="Team pivots; if idle, capacity throttled to protect commercial investment.",
                approval_pathway="Product Manager triggers; DM & PMO Lead agree standby / backlog relief.",
            ),
        ]
    else:
        return [
            ClassificationGuideRow(
                classification="Clarification",
                operational_characteristics="Detailing activity requirements, clarifying assessment criteria, or refining execution approach.",
                budget_milestone_impact="Consumes planned weekly hours; zero variance to burn rate.",
                approval_pathway="Talent PM leads (DM supports if needed); logged in Decision Log.",
            ),
            ClassificationGuideRow(
                classification="Reprioritization",
                operational_characteristics="Reordering work priorities, resequencing tasks, or deferring non-critical activities.",
                budget_milestone_impact="Zero budget impact; effort stays within weekly envelope.",
                approval_pathway="Talent PM leads with Client (DM aligns burn); logged in Decision Log.",
            ),
            ClassificationGuideRow(
                classification="Expansion",
                operational_characteristics="Introducing new workstreams, adding roles, or expanding scope beyond authorized NTE hours.",
                budget_milestone_impact="Requires contractual NTE ceiling increase or added billing.",
                approval_pathway=ROLE_TRIGGER_OUT_OF_ENVELOPE_CONCISE.format(action="route NTE Increase for client sign-off."),
            ),
            ClassificationGuideRow(
                classification="Dependency Impact",
                operational_characteristics="Third-party outages, delayed data/environment access, or unavailable client SMEs.",
                budget_milestone_impact="Team pivots; if unresolvable, capacity throttled to avoid burn.",
                approval_pathway=ROLE_TRIGGER_OUT_OF_ENVELOPE_CONCISE.format(action="agree standby / commercial adjustment."),
            ),
        ]


def build_table5_fallback_examples(baseline: StartupKitBaseline, variant: str) -> List[PracticalDecisionExample]:
    """Deterministic fallback synthesizing 4 grounded practical decision scenarios if LLM synthesis is bypassed or unavailable."""
    is_fixed = variant == "Fixed Bid"
    proj_name = baseline.project_name or "Project"
    
    # Grounding elements from real baseline
    deliv_name = baseline.deliverables[0].name if baseline.deliverables else "Core Solution Deliverable"
    dep_desc = baseline.dependencies_assumptions[0].description if baseline.dependencies_assumptions else "Client cloud environment and API credentials"
    excl_desc = baseline.charter.exclusions[0] if (baseline.charter and baseline.charter.exclusions) else "Third-party platform legacy remediation and custom reporting integrations"

    if is_fixed:
        return [
            PracticalDecisionExample(
                classification="Clarification",
                scenario_description=f"During execution of '{deliv_name}', the client requests adjusting the data validation logic and schema error formatting to align with internal data naming standards.",
                analysis="The request refines internal formatting within the agreed deliverable boundary without adding new functional workflows or altering milestone delivery dates.",
                resolution_and_governance="Classified as Clarification. Talent PM leads resolution and approves refinement within active delivery cycle (Delivery Manager supporting); logged in Decision Log with zero impact on milestone price or delivery schedule.",
            ),
            PracticalDecisionExample(
                classification="Reprioritization",
                scenario_description=f"The client requests resequencing two equivalent-effort work items within '{deliv_name}' so a higher-priority component is delivered first to support an upcoming stakeholder review.",
                analysis="The two items have equivalent estimated effort and fall entirely within the authorized milestone boundary. Total effort and completion date are unaffected.",
                resolution_and_governance="Classified as Reprioritization. Talent PM leads trade-off with Client Lead (Delivery Manager supporting); documented in Decision Log with no change to contract price.",
            ),
            PracticalDecisionExample(
                classification="Expansion",
                scenario_description=f"The client requests extending '{deliv_name}' to incorporate '{excl_desc}', which was explicitly excluded in the SOW.",
                analysis="The requested functionality represents out-of-scope work that requires additional architectural build, testing, and dedicated effort not budgeted in the fixed fee.",
                resolution_and_governance="Classified as Expansion. Talent PM triggers event and halts out-of-scope work; routed to Delivery Manager and PMO Lead to draft formal Change Order with additional fee and milestone extension for client executive sign-off.",
            ),
            PracticalDecisionExample(
                classification="Dependency Impact",
                scenario_description=f"Delivery is blocked because '{dep_desc}' is delayed past the scheduled validation date.",
                analysis="The contractual dependency is a prerequisite for deliverable verification and end-to-end testing, impeding milestone sign-off through no fault of the delivery team.",
                resolution_and_governance="Classified as Dependency Impact. Talent PM triggers blocker escalation; routed to Delivery Manager and PMO Lead to adjust downstream milestone gates day-for-day under the contractual Schedule Relief protocol.",
            ),
        ]
    elif variant == "Programmatic":
        return [
            PracticalDecisionExample(
                classification="Clarification",
                scenario_description=f"During active sprint delivery for '{deliv_name}', the client PO clarifies acceptance criteria and edge-case behavior for a user story.",
                analysis="Clarifies backlog task specifications within the active sprint without introducing unvetted workstreams or exceeding agreed weekly team capacity.",
                resolution_and_governance="Classified as Clarification. Product Manager leads resolution with Client PO (Delivery Manager supporting); logged in Decision Log with zero change to flat weekly retainer.",
            ),
            PracticalDecisionExample(
                classification="Reprioritization",
                scenario_description=f"The client PO requests reordering the sprint backlog to prioritize a higher-value backlog item ahead of a lower-priority item within '{deliv_name}'.",
                analysis="The client PO exercises contractual rights to resequence sprint backlog priorities within agreed roadmap boundaries and team capacity without requiring a Change Order.",
                resolution_and_governance="Classified as Reprioritization. Client Product Owner decides trade-off; Product Manager facilitates and confirms capacity within weekly envelope; zero Change Order required.",
            ),
            PracticalDecisionExample(
                classification="Expansion",
                scenario_description=f"The client requests adding '{excl_desc}' into active sprint backlogs, requiring dedicated engineering capacity beyond the agreed weekly team ceiling.",
                analysis="The requested functionality exceeds the contracted weekly team capacity ceiling and falls outside the agreed product roadmap boundaries.",
                resolution_and_governance="Classified as Expansion. Product Manager triggers event; routed to Delivery Manager and PMO Lead to evaluate capacity expansion and execute a formal SOW Amendment with updated weekly retainer fee.",
            ),
            PracticalDecisionExample(
                classification="Dependency Impact",
                scenario_description=f"The client fails to provide Definition-of-Ready user stories for the upcoming sprint, leaving an insufficient buffer of ready backlog for '{deliv_name}'.",
                analysis="Breaches the core dependency to maintain a sufficient buffer of Definition-of-Ready backlog, creating immediate risk of idle team capacity.",
                resolution_and_governance="Classified as Dependency Impact. Product Manager triggers blocker and pivots team to secondary technical debt tasks; routed to Delivery Manager and PMO Lead to issue dependency notice and enact stand-down protocol if unblocked work is exhausted.",
            ),
        ]
    else:
        return [
            PracticalDecisionExample(
                classification="Clarification",
                scenario_description=f"During delivery review for '{deliv_name}', the client lead clarifies the acceptance criteria for error notification handling.",
                analysis="Clarifies implementation details for an authorized task without expanding project scope or exceeding weekly capacity.",
                resolution_and_governance="Classified as Clarification. Talent PM leads task clarification and updates acceptance criteria (Delivery Manager supporting); executed within standard weekly capacity.",
            ),
            PracticalDecisionExample(
                classification="Reprioritization",
                scenario_description=f"The client requests deferring lower-priority tasks within '{deliv_name}' to expedite a higher-priority work item of equivalent effort in the upcoming delivery cycle.",
                analysis="Total estimated effort and weekly team capacity remain balanced, shifting focus without increasing overall effort burn.",
                resolution_and_governance="Classified as Reprioritization. Talent PM leads task resequencing with Client Lead; Delivery Manager confirms burn rate stays within weekly hours cap.",
            ),
            PracticalDecisionExample(
                classification="Expansion",
                scenario_description=f"The client requests spinning up an additional work stream to build '{excl_desc}', which will cause total project spend to exceed the contractual NTE ceiling.",
                analysis="Adding new functional scope and dedicated engineering capacity represents a material scope expansion beyond the authorized NTE budget envelope.",
                resolution_and_governance="Classified as Expansion. Talent PM triggers event; Delivery Manager and PMO Lead prepare forecast impact assessment and route Work Authorization / NTE ceiling increase for client executive execution.",
            ),
            PracticalDecisionExample(
                classification="Dependency Impact",
                scenario_description=f"Development on '{deliv_name}' is impeded due to an unplanned outage and delayed access provisioning for '{dep_desc}'.",
                analysis="The access blocker prevents engineering progress on primary delivery tasks, creating a risk of inefficient hours burn.",
                resolution_and_governance="Classified as Dependency Impact. Talent PM triggers blocker and pivots team to secondary work packages; Delivery Manager and PMO Lead escalate to Client Sponsor to agree standby or throttle capacity without wasteful burn.",
            ),
        ]
