"""Data specification for PS Governance Kickoff Deck generator (HTL-72)."""

from dataclasses import dataclass, field
from typing import List, Literal, Optional, Tuple
from src.generators.governance_deck.trace import GovernanceDeckTraceManifest


@dataclass
class Slide1Model:
    """Model for Slide 1 (Title slide)."""
    client_name: str
    project_name: str


@dataclass
class ChangeMatrixCard:
    """One card on Slide 11 (Change Decision Matrix - HTL-109)."""
    classification: str
    operational_characteristics: str
    budget_milestone_impact: str
    decision_pathway: str


@dataclass
class Slide11ChangeMatrixModel:
    """Model for Slide 11 (Change Decision Matrix - HTL-109)."""
    kicker: str = "DECISION RIGHTS IN PRACTICE"
    title: str = "Change Decision Matrix"
    footer_banner: str = (
        "To keep commitments consistent, please work with your DM and PMO before agreeing "
        "to changes that impact scope, timeline, or commercial terms."
    )
    cards: List[ChangeMatrixCard] = field(default_factory=list)


@dataclass
class Slide13WhyModel:
    """Model for Slide 13 (Project Success Agreement - Why We're Here - Lifted Client Slide 5)."""
    why_are_we_doing_this: str
    what_problem_are_we_solving: str
    what_does_success_look_like: str


@dataclass
class WorkstreamBlock:
    """One workstream block on Slide 14."""
    title: str
    deliverables: List[str] = field(default_factory=list)
    overflow_count: int = 0


@dataclass
class Slide14DeliverModel:
    """Model for Slide 14 (Project Success Agreement - What We Will Deliver - Lifted Client Slide 6)."""
    workstreams: List[WorkstreamBlock] = field(default_factory=list)
    solution_overview: str = ""
    out_of_scope: List[str] = field(default_factory=list)


@dataclass
class AcceptanceCriterionRow:
    """One deliverable row in Slide 15 Deliverable Acceptance Criteria table (HTL-72)."""
    deliverable_id: str
    deliverable_name: str
    acceptance_criteria: List[str] = field(default_factory=list)
    milestone_gate: str = ""
    wbs_code: str = ""


@dataclass
class Slide15AcceptanceCriteriaModel:
    """Model for Slide 15 (Acceptance Criteria - Phase 2)."""
    rows: List[AcceptanceCriterionRow] = field(default_factory=list)


@dataclass
class AcceptanceCardData:
    """One governance deep-dive card on Slide 16 (HTL-74 Option C)."""
    title: str
    stage_label: str
    steps: List[Tuple[Optional[str], str]] = field(default_factory=list)


@dataclass
class Slide16AcceptanceNarrativeModel:
    """Model for Slide 16 (How Milestone Acceptance Works - Phase 2 / HTL-74 Option C)."""
    kicker: str = "PROJECT SUCCESS AGREEMENT"
    title: str = "How milestone acceptance works"
    subtitle: str = "Workflow, review turnarounds, remediation thresholds, and sign-off protocols for the Talent Team."
    narrative: str = ""
    tier: str = "Tier 1"
    cards: List[AcceptanceCardData] = field(default_factory=list)


Slide16Data = Slide16AcceptanceNarrativeModel


@dataclass
class ApproachCard:
    """One approach card on Slide 17 (Approach - Phase 2)."""
    category: str
    title: str
    lead: str
    bullets: List[str] = field(default_factory=list)


@dataclass
class Slide17ApproachModel:
    """Model for Slide 17 (Approach 3-card layout - Phase 2)."""
    kicker: str = "PROJECT SUCCESS AGREEMENT"
    title: str = "Approach"
    subtitle: str = "Execution phases, workstream deliverables, and governance model."
    cards: List[ApproachCard] = field(default_factory=list)


@dataclass
class RiskItem:
    """One risk row on Slide 18."""
    id: str
    description: str
    prob_impact: str
    mitigation: str
    target_date: str = "TBD"
    severity_score: int = 0


@dataclass
class Slide18RisksModel:
    """Model for Slide 18 (Initial Risk Register - Lifted Client Slide 12)."""
    risks: List[RiskItem] = field(default_factory=list)


@dataclass
class EngagementOverviewModel:
    """Model for Programmatic Slide 14 Overview table (Engagement at a glance - HTL-118)."""
    client_name: str = ""
    project_name: str = ""
    dates: str = ""
    duration_cadence: str = ""
    working_window: str = ""
    tools_environments: str = ""
    sponsor_name: str = ""
    product_owner_name: str = ""
    approver_name: str = ""
    tech_contact_name: str = ""
    other_stakeholder_role: str = ""
    other_stakeholder_name: str = ""
    other_stakeholder_involvement: str = ""


@dataclass
class NextStepItem:
    """One next step row on Slide 19."""
    owner: str
    action: str
    due: str = "TBD"
    due_source: Literal["extracted", "synthetic_default", "tbd"] = "synthetic_default"


@dataclass
class Slide19NextStepsModel:
    """Model for Slide 19 (Next Steps - Lifted Client Slide 15)."""
    next_steps: List[NextStepItem] = field(default_factory=list)


@dataclass
class GovernanceDeckModel:
    """Complete data model representing the populated PS Governance Kickoff Deck."""
    project_name: str
    slide1: Slide1Model
    slide13: Slide13WhyModel
    slide14: Slide14DeliverModel
    slide18: Slide18RisksModel
    slide19: Slide19NextStepsModel
    contract_type: str = ""
    slide11: Slide11ChangeMatrixModel = field(default_factory=Slide11ChangeMatrixModel)
    slide14_overview: EngagementOverviewModel = field(default_factory=EngagementOverviewModel)
    slide15: Slide15AcceptanceCriteriaModel = field(default_factory=Slide15AcceptanceCriteriaModel)
    slide16: Slide16AcceptanceNarrativeModel = field(default_factory=Slide16AcceptanceNarrativeModel)
    slide17: Slide17ApproachModel = field(default_factory=Slide17ApproachModel)
    manifest: GovernanceDeckTraceManifest = field(default_factory=lambda: GovernanceDeckTraceManifest(project_name=""))
    condensation_escalation_notes: List[str] = field(default_factory=list)
