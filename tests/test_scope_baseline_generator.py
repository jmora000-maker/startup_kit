"""Comprehensive test suite for Scope Baseline generator (HTL-108)."""

import tempfile
from pathlib import Path
import docx
import pytest

from src.core.models import (
    StartupKitBaseline,
    ProjectStartupCharter,
    SOWInterpretationSummary,
    Deliverable,
    Milestone,
    DependencyAssumptionItem,
    CommercialGuardrail,
)
from src.core.outputs import OutputSelection, RunResult
from src.generators.scope_baseline import (
    export_scope_baseline,
    build_scope_baseline_document,
    write_scope_baseline_docx,
    validate_scope_baseline_document,
    ScopeBaselineResult,
    ScopeBaselineDocument,
)
from src.generators.scope_baseline.templates import resolve_contract_variant
from src.generators.scope_baseline.models import (
    ScopeBaselineTable5Extraction,
    PracticalDecisionExample,
)
from src.review_ui.generate import (
    validate_output_selection,
    collect_download_targets,
)
from src.review_ui.facts import label_for_generated_file


def _create_sample_baseline(contract_type: str = "Time and Materials") -> StartupKitBaseline:
    charter = ProjectStartupCharter(
        project_name="Syngenta Pipeline Pilot",
        client_name="Syngenta",
        contract_type=contract_type,
        governance_tier="Partnered",
        delivery_model="Toptal Talent Team (Agile/Milestone Hybrid)",
        project_purpose="Accelerate pipeline pilot delivery and establish data engineering foundation.",
        problem_statement="Legacy data pipeline throughput is insufficient for real-time agronomic analytics.",
        delivery_objectives=["Deploy pilot pipeline", "Validate ingestion latency < 5 minutes"],
        high_level_scope=["Core ingestion pipeline", "Cloud data warehouse staging", "Data validation APIs"],
        exclusions=["Legacy on-premise database remediation", "Third-party ERP integration", "Production 24/7 on-call support"],
        key_deliverables_summary=["DEL-01: Architecture Design", "DEL-02: Pipeline Implementation"],
    )
    sow_int = SOWInterpretationSummary(
        contracted_deliverables=["Architecture Blueprint", "Data Pipeline MVP"],
        out_of_scope_items=["Legacy ERP Migration", "Custom Reporting Portal"],
        platform_environment_commitments=["AWS Glue", "Snowflake Staging Environment"],
        dependencies=["Client AWS environment access", "Sample agronomic dataset provision"],
        customer_obligations=["Provide cloud credentials within 3 business days of kickoff"],
    )
    delivs = [
        Deliverable(id="DEL-01", name="Architecture Blueprint", description="Technical architecture document and data flow diagrams"),
        Deliverable(id="DEL-02", name="Pipeline MVP", description="Production-ready ingestion pipeline with automated unit testing"),
    ]
    deps = [
        DependencyAssumptionItem(
            id="DEP-01",
            type="Dependency",
            description="Client cloud VPC access and IAM roles",
            impact_if_unmet="Deployment delayed; milestone gate blocked",
        )
    ]
    guardrails = CommercialGuardrail(
        contract_type_implication=f"Operates under {contract_type} governance.",
        approved_work_rule="Only authorized project scope is permitted.",
        change_control_trigger="Scope addition or budget variance > 10%",
    )
    return StartupKitBaseline(
        project_name="Syngenta Pipeline Pilot",
        contract_type=contract_type,
        governance_tier="Partnered",
        charter=charter,
        sow_interpretation=sow_int,
        deliverables=delivs,
        dependencies_assumptions=deps,
        commercial_guardrails=guardrails,
    )


def test_variant_resolution():
    assert resolve_contract_variant("Fixed Bid") == "Fixed Bid"
    assert resolve_contract_variant("Fixed-Price Milestone") == "Fixed Bid"
    assert resolve_contract_variant("Time and Materials") == "Time and Materials"
    assert resolve_contract_variant("T&M Hourly") == "Time and Materials"
    assert resolve_contract_variant(None) == "Time and Materials"
    assert resolve_contract_variant("Unrecognized Custom Type") == "Time and Materials"


def test_build_scope_baseline_fixed_bid():
    baseline = _create_sample_baseline("Fixed Bid")
    doc_model = build_scope_baseline_document(baseline)

    assert doc_model.project_name == "Syngenta Pipeline Pilot"
    assert doc_model.contract_variant == "Fixed Bid"
    assert len(doc_model.table1_summary) == 5
    assert len(doc_model.table2_change_matrix) == 4
    assert doc_model.table3_decision_rules == []
    assert len(doc_model.table4_classification_guide) == 4
    # Expansion row dropped by Prompt C follow-up commercial safety net ('Change Order' / 'fixed fee')
    assert len(doc_model.table5_examples) == 3
    assert all(e.classification != "Expansion" for e in doc_model.table5_examples)

    # Neutral label verification & removed Row 6
    t1_dims = [r.dimension for r in doc_model.table1_summary]
    assert "Delivery Model & Service Boundaries" in t1_dims
    assert "Depth of Advisory Services" not in t1_dims
    assert "Commercial Controls & Governance" not in t1_dims

    # Validation reports only the intentionally dropped Table 5 row
    findings = validate_scope_baseline_document(doc_model)
    assert all("4 examples" in f or "classifications mismatch" in f for f in findings)


def test_build_scope_baseline_time_and_materials():
    baseline = _create_sample_baseline("Time and Materials")
    doc_model = build_scope_baseline_document(baseline)

    assert doc_model.project_name == "Syngenta Pipeline Pilot"
    assert doc_model.contract_variant == "Time and Materials"
    assert len(doc_model.table1_summary) == 5
    assert len(doc_model.table2_change_matrix) == 4
    assert doc_model.table3_decision_rules == []
    assert len(doc_model.table4_classification_guide) == 4
    # Reprioritization row dropped by Prompt C follow-up commercial safety net ('burn rate')
    assert len(doc_model.table5_examples) == 3

    # Classification check
    t5_classes = {e.classification for e in doc_model.table5_examples}
    assert t5_classes == {"Clarification", "Expansion", "Dependency Impact"}

    # Validation reports only the intentionally dropped Table 5 row
    findings = validate_scope_baseline_document(doc_model)
    assert all("4 examples" in f or "classifications mismatch" in f for f in findings)


def test_export_scope_baseline_docx_fixed_bid():
    baseline = _create_sample_baseline("Fixed Bid")
    with tempfile.TemporaryDirectory() as tmp_dir:
        out_path = Path(tmp_dir)
        result: ScopeBaselineResult = export_scope_baseline(baseline, out_path)

        assert result.file_path.exists()
        assert result.file_path.name == "Syngenta_Pipeline_Pilot_Scope_Baseline_Fixed_Bid.docx"
        assert result.variant == "Fixed Bid"
        assert result.tables_count == 4
        assert result.examples_count == 3

        # Read back document with python-docx
        doc = docx.Document(str(result.file_path))
        assert len(doc.tables) == 5  # 1 callout box table + 4 content tables

        # Table 1: Scope Baseline Summary
        t1 = doc.tables[1]
        assert len(t1.rows) == 6  # header + 5 data rows
        assert "Engagement Objective & Purpose" in t1.rows[1].cells[0].text
        assert "Delivery Model & Service Boundaries" in t1.rows[4].cells[0].text


def test_export_scope_baseline_docx_tm():
    baseline = _create_sample_baseline("Time and Materials")
    with tempfile.TemporaryDirectory() as tmp_dir:
        out_path = Path(tmp_dir)
        result: ScopeBaselineResult = export_scope_baseline(baseline, out_path)

        assert result.file_path.exists()
        assert result.file_path.name == "Syngenta_Pipeline_Pilot_Scope_Baseline_Time_and_Materials.docx"
        assert result.variant == "Time and Materials"
        assert result.tables_count == 4
        assert result.examples_count == 3

        # Read back document with python-docx
        doc = docx.Document(str(result.file_path))
        assert len(doc.tables) == 5


def test_table5_mock_llm_synthesis():
    baseline = _create_sample_baseline("Fixed Bid")

    class FakeLLMClient:
        def generate_structured(self, prompt, schema, system_prompt=None):
            return ScopeBaselineTable5Extraction(
                examples=[
                    PracticalDecisionExample(
                        classification="Clarification",
                        scenario_description="Refining data schema validation format for DEL-01.",
                        analysis="Minor formatting update within deliverable boundary.",
                        resolution_and_governance="Talent PM leads resolution (Delivery Manager supporting); logged in Decision Log with zero cost impact.",
                    ),
                    PracticalDecisionExample(
                        classification="Reprioritization",
                        scenario_description="Swapping module sequence in DEL-02.",
                        analysis="Equal effort trade-off.",
                        resolution_and_governance="Talent PM leads trade-off with Client Lead (Delivery Manager supporting); logged in Decision Log with no milestone date change.",
                    ),
                    PracticalDecisionExample(
                        classification="Expansion",
                        scenario_description="Adding third-party ERP integration.",
                        analysis="Exceeds stated fixed bid scope.",
                        resolution_and_governance="Talent PM triggers event; routed to Delivery Manager and PMO Lead for formal Change Order and fee adjustment.",
                    ),
                    PracticalDecisionExample(
                        classification="Dependency Impact",
                        scenario_description="Client AWS access delayed by 10 days.",
                        analysis="Blocks milestone testing.",
                        resolution_and_governance="Talent PM triggers blocker; routed to Delivery Manager and PMO Lead to enact Schedule relief day-for-day.",
                    ),
                ]
            )

    doc_model = build_scope_baseline_document(baseline, llm_client=FakeLLMClient())
    # Mock Expansion row mentions 'fixed bid' and 'Change Order', so commercial safety net drops it
    assert len(doc_model.table5_examples) == 3
    assert doc_model.table5_examples[0].scenario_description.startswith("Refining data schema")
    assert all(e.classification != "Expansion" for e in doc_model.table5_examples)
    findings = validate_scope_baseline_document(doc_model)
    assert all("4 examples" in f or "classifications mismatch" in f for f in findings)


def test_ui_and_outputs_integration():
    # 1. OutputSelection
    out_sel = OutputSelection(scope_baseline=True)
    assert out_sel.scope_baseline is True

    # 2. validate_output_selection
    assert validate_output_selection(OutputSelection(scope_baseline=True)) is None
    assert validate_output_selection(scope_baseline=True) is None
    assert validate_output_selection(OutputSelection(kit=False, workbook=False, slides=False, client_deck=False, scope_baseline=False)) is not None

    # 3. collect_download_targets
    fake_path = Path("Syngenta_Scope_Baseline_Fixed_Bid.docx")
    run_result = RunResult(
        scope_baseline=ScopeBaselineResult(
            file_path=fake_path,
            variant="Fixed Bid",
            project_name="Syngenta",
        )
    )
    targets = collect_download_targets(run_result)
    assert any(t.label == "Scope Baseline (.docx)" for t in targets)

    # 4. label_for_generated_file
    assert label_for_generated_file("Syngenta_Scope_Baseline_Fixed_Bid.docx") == "Scope Baseline (.docx)"
    assert label_for_generated_file("Syngenta_Scope_Baseline_Time_and_Materials.docx") == "Scope Baseline (.docx)"


def test_methodology_neutrality_no_agile_jargon_in_scope_baseline():
    """Verify that neither Fixed Bid nor T&M Scope Baseline text contains hardcoded Agile/Scrum jargon."""
    import re

    banned_agile_patterns = [
        r"\bsprint(?:s)?\b",
        r"\bbacklog(?:s)?\b",
        r"\bproduct owner\b",
        r"\buser stor(?:y|ies)\b",
        r"\bstandup(?:s)?\b",
        r"\bceremon(?:y|ies)\b",
        r"\bstory points\b",
        r"\bepics?\b",
    ]

    for variant in ("Fixed Bid", "Time and Materials"):
        baseline = _create_sample_baseline(variant)
        doc_model = build_scope_baseline_document(baseline)

        # Collect all generated text across all 5 tables
        all_text_fragments = []
        for r in doc_model.table1_summary:
            all_text_fragments.extend([r.dimension, r.authorized_work, r.excluded_scope])
        for r in doc_model.table2_change_matrix:
            all_text_fragments.extend([r.classification, r.trigger_condition, r.governance_action, r.commercial_impact])
        for r in doc_model.table3_decision_rules:
            all_text_fragments.extend([r.control_dimension, r.governing_rule, r.boundary_violation_trigger, r.commercial_control_route])
        for r in doc_model.table4_classification_guide:
            all_text_fragments.extend([r.classification, r.operational_characteristics, r.budget_milestone_impact, r.approval_pathway])
        for e in doc_model.table5_examples:
            all_text_fragments.extend([e.classification, e.scenario_description, e.analysis, e.resolution_and_governance])

        full_doc_text = " ".join(all_text_fragments)

        for pat in banned_agile_patterns:
            matches = re.findall(pat, full_doc_text, flags=re.IGNORECASE)
            assert not matches, f"Found forbidden Agile/Scrum term matching '{pat}' in {variant} Scope Baseline: {matches}"


@pytest.mark.parametrize(
    "contract_type,expected_slug",
    [
        ("Fixed Bid", "Fixed_Bid"),
        ("Time and Materials", "Time_and_Materials"),
        ("Programmatic", "Programmatic"),
    ],
)
def test_bas04_single_contract_variant_per_run(contract_type: str, expected_slug: str, tmp_path: Path):
    """BAS-04: Each run produces exactly one contract-type variant and excludes the other two."""
    from src.review_ui.constants import CONTRACT_TYPES

    assert contract_type in CONTRACT_TYPES

    variant_markers = {
        "Fixed Bid": [
            "fixed-fee milestone price",
            "post-delivery custom enhancements without an approved Change Order",
            "formal Change Order with revised pricing and timeline",
        ],
        "Time and Materials": [
            "authorized weekly hourly capacity",
            "total NTE fee ceiling or extended billing authorization",
            "unapproved staffing additions",
        ],
        "Programmatic": [
            "Client PO decides; Product Manager confirms capacity; zero CO required.",
            "flat weekly fee; sprint backlog rebalanced",
            "Definition-of-Ready backlog",
        ],
    }
    variant_slugs = {
        "Fixed Bid": "Fixed_Bid",
        "Time and Materials": "Time_and_Materials",
        "Programmatic": "Programmatic",
    }

    baseline = _create_sample_baseline(contract_type)
    result = export_scope_baseline(baseline, tmp_path, llm_client=None)

    # Exactly one .docx file emitted, matching only the requested variant slug
    emitted_files = list(tmp_path.glob("*.docx"))
    assert len(emitted_files) == 1
    assert emitted_files[0] == result.file_path
    assert result.variant == contract_type
    assert expected_slug in result.file_path.name
    for other_variant, other_slug in variant_slugs.items():
        if other_variant != contract_type:
            assert other_slug not in result.file_path.name

    # Collect all rendered text from paragraphs, table cells, and footers
    rendered_doc = docx.Document(str(result.file_path))
    parts = [p.text for p in rendered_doc.paragraphs]
    for table in rendered_doc.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.append(cell.text)
    for section in rendered_doc.sections:
        for p in section.footer.paragraphs:
            parts.append(p.text)
    full_text = "\n".join(parts)

    # Selected variant's distinguishing framing IS present
    for marker in variant_markers[contract_type]:
        assert marker in full_text, f"Expected marker missing for {contract_type}: {marker!r}"

    # Other two variants' distinguishing framing and labels are ABSENT
    for other_variant, markers in variant_markers.items():
        if other_variant == contract_type:
            continue
        assert f"Commercial Structure: {other_variant}" not in full_text
        for marker in markers:
            assert marker not in full_text, (
                f"Found {other_variant} marker {marker!r} leaking into {contract_type} Scope Baseline"
            )


@pytest.mark.parametrize("variant", ["Fixed Bid", "Time and Materials", "Programmatic"])
def test_bas08_prompt_enrichment_and_variant_trimming(variant: str):
    """BAS-08 Part A: Table 5 prompt includes full metadata and only the matching Rule 4 framing block."""
    from src.generators.scope_baseline.builder import COMMERCIAL_FRAMING_RULES

    baseline = _create_sample_baseline(variant)
    baseline.dependencies_assumptions[0].owner = "Client Cloud Lead"
    baseline.dependencies_assumptions[0].required_validation_date = "2027-01-15"

    captured_prompts = []

    class CapturingLLMClient:
        def generate_structured(self, prompt, schema, system_prompt=None):
            captured_prompts.append(prompt)
            if variant == "Programmatic":
                res_clar = "Product Manager leads Clarification within active sprint; Delivery Manager supports and PMO Lead is informed."
                res_repri = "Client PO decides swap and Product Manager confirms capacity; no Change Order required."
                res_exp = "Product Manager triggers event; routed to Delivery Manager and PMO Lead for scope review and retainer amendment."
                res_dep = "Product Manager triggers blocker; routed to Delivery Manager and PMO Lead to initiate stand-down protocol."
            elif variant == "Fixed Bid":
                res_clar = "Talent PM leads resolution (Delivery Manager supporting); logged in Decision Log with zero cost impact."
                res_repri = "Talent PM leads trade-off (Delivery Manager supporting); logged in Decision Log with no milestone date change."
                res_exp = "Talent PM triggers event; routed to Delivery Manager and PMO Lead to draft formal Change Order."
                res_dep = "Talent PM triggers blocker; routed to Delivery Manager and PMO Lead to enact day-for-day Schedule Relief."
            else:
                res_clar = "Talent PM leads resolution (Delivery Manager supporting); logged in Decision Log."
                res_repri = "Talent PM leads trade-off within authorized weekly capacity (Delivery Manager supporting)."
                res_exp = "Talent PM triggers event; routed to Delivery Manager and PMO Lead for Work Authorization."
                res_dep = "Talent PM triggers blocker; routed to Delivery Manager and PMO Lead to agree standby."
            return ScopeBaselineTable5Extraction(
                examples=[
                    PracticalDecisionExample(
                        classification="Clarification",
                        scenario_description="Adjusting field formatting in DEL-01 Architecture Blueprint.",
                        analysis="Refinement inside the authorized deliverable boundary.",
                        resolution_and_governance=res_clar,
                    ),
                    PracticalDecisionExample(
                        classification="Reprioritization",
                        scenario_description="Swapping two validation tasks inside DEL-02 Pipeline MVP.",
                        analysis="Equivalent complexity trade-off inside the authorized scope envelope.",
                        resolution_and_governance=res_repri,
                    ),
                    PracticalDecisionExample(
                        classification="Expansion",
                        scenario_description="Client asks to add Third-party ERP integration.",
                        analysis="Explicitly excluded from the authorized baseline.",
                        resolution_and_governance=res_exp,
                    ),
                    PracticalDecisionExample(
                        classification="Dependency Impact",
                        scenario_description="DEP-01 client cloud VPC access is delayed.",
                        analysis="Blocks downstream integration validation.",
                        resolution_and_governance=res_dep,
                    ),
                ]
            )

    build_scope_baseline_document(baseline, llm_client=CapturingLLMClient())
    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]

    # Enriched deliverable description & dependency metadata
    assert "Technical architecture document and data flow diagrams" in prompt
    assert "Production-ready ingestion pipeline with automated unit testing" in prompt
    assert "DEP-01 (Dependency): Client cloud VPC access and IAM roles" in prompt
    assert "owner=Client Cloud Lead" in prompt
    assert "target_date=2027-01-15" in prompt
    assert "impact=Deployment delayed; milestone gate blocked" in prompt

    # New charter & governance context fields
    assert "Governance Tier: Partnered" in prompt
    assert "Problem Statement: Legacy data pipeline throughput is insufficient" in prompt
    assert "Delivery Objectives: Deploy pilot pipeline; Validate ingestion latency < 5 minutes" in prompt

    # Rule 1 Expansion mentions Programmatic alongside Fixed Bid and T&M
    assert "Retainer Amendment (Programmatic)" in prompt

    # Rule 3 anti-boilerplate instructions
    assert "DISTINCT project entities" in prompt
    assert "Do NOT copy the Rule 1-4 archetype wording verbatim" in prompt
    assert 'When grounding fields are genuinely "None specified"' in prompt

    # Rule 4 includes ONLY the matching variant's framing rule
    assert COMMERCIAL_FRAMING_RULES[variant] in prompt
    for other_variant, other_rule in COMMERCIAL_FRAMING_RULES.items():
        if other_variant != variant:
            assert other_rule not in prompt


def test_bas08_grounding_flags_generic_and_reused_entity_and_retries():
    """BAS-08 Part B: generic boilerplate and single-entity reuse trigger retryable BAS-08 findings."""
    from src.generators.scope_baseline.validator import critique_table5_grounding

    baseline = _create_sample_baseline("Fixed Bid")

    def _make_examples(d_clar: str, d_repri: str, d_exp: str, d_dep: str) -> ScopeBaselineTable5Extraction:
        return ScopeBaselineTable5Extraction(
            examples=[
                PracticalDecisionExample(
                    classification="Clarification",
                    scenario_description=d_clar,
                    analysis="Minor refinement within authorized scope.",
                    resolution_and_governance="Talent PM leads resolution (Delivery Manager supporting); logged in Decision Log.",
                ),
                PracticalDecisionExample(
                    classification="Reprioritization",
                    scenario_description=d_repri,
                    analysis="Equivalent effort trade-off inside authorized envelope.",
                    resolution_and_governance="Talent PM leads trade-off (Delivery Manager supporting); logged in Decision Log.",
                ),
                PracticalDecisionExample(
                    classification="Expansion",
                    scenario_description=d_exp,
                    analysis="Outside the stated baseline boundary.",
                    resolution_and_governance="Talent PM triggers event; routed to Delivery Manager and PMO Lead for formal Change Order.",
                ),
                PracticalDecisionExample(
                    classification="Dependency Impact",
                    scenario_description=d_dep,
                    analysis="External blocker impacting verification.",
                    resolution_and_governance="Talent PM triggers blocker; routed to Delivery Manager and PMO Lead for Schedule Relief.",
                ),
            ]
        )

    # Attempt 1: Generic boilerplate (zero project entities + negative-list phrases)
    generic_payload = _make_examples(
        "Stakeholder asks to reorder columns in an already-authorized deliverable.",
        "Stakeholder asks to swap two generic tasks; the baseline does not list deliverables.",
        "Sponsor asks for an additional environment that was never part of the plan.",
        "Client delays access provisioning past kickoff.",
    )
    generic_findings = critique_table5_grounding(generic_payload.examples, baseline)
    assert all(f.check_id == "BAS-08" and f.retryable for f in generic_findings)
    assert any("reorder columns" in f.message for f in generic_findings)
    assert any("already-authorized deliverable" in f.message for f in generic_findings)
    assert any("baseline does not list deliverables" in f.message for f in generic_findings)
    assert any("additional environment that was never part of" in f.message for f in generic_findings)
    assert any("fewer than 2 distinct project entities" in f.message for f in generic_findings)

    # Attempt 2: Single entity (DEL-01) reused across all 4 rows
    reused_payload = _make_examples(
        "Adjusting diagram labels inside DEL-01.",
        "Reordering review sections inside DEL-01.",
        "Extending DEL-01 with unapproved reporting widgets.",
        "Waiting on client feedback to finalize DEL-01.",
    )
    reused_findings = critique_table5_grounding(reused_payload.examples, baseline)
    assert len(reused_findings) == 1
    assert reused_findings[0].check_id == "BAS-08"
    assert reused_findings[0].retryable is True
    assert "fewer than 2 distinct project entities" in reused_findings[0].message

    # Attempt 3: Grounded across distinct entities -> passes cleanly
    valid_payload = _make_examples(
        "Adjusting schema validation formatting for DEL-01 Architecture Blueprint.",
        "Reordering automated unit test checks inside DEL-02 Pipeline MVP.",
        "Sponsor requests adding Third-party ERP integration outside baseline.",
        "DEP-01 client cloud VPC access is delayed past the target date.",
    )
    assert critique_table5_grounding(valid_payload.examples, baseline) == []

    # Verify full retry loop appends BAS-08 critique feedback and succeeds on attempt 3
    responses = [generic_payload, reused_payload, valid_payload]
    seen_prompts = []

    class RetryingLLMClient:
        def generate_structured(self, prompt, schema, system_prompt=None):
            seen_prompts.append(prompt)
            return responses[len(seen_prompts) - 1]

    doc_model = build_scope_baseline_document(
        baseline, llm_client=RetryingLLMClient(), max_retries=2
    )
    assert len(seen_prompts) == 3
    assert "CRITIQUE FEEDBACK FROM PREVIOUS ATTEMPT (Retry #1" in seen_prompts[1]
    assert "[BAS-08]" in seen_prompts[1]
    assert "CRITIQUE FEEDBACK FROM PREVIOUS ATTEMPT (Retry #2" in seen_prompts[2]
    assert "fewer than 2 distinct project entities" in seen_prompts[2]
    assert [e.classification for e in doc_model.table5_examples] == [
        "Clarification",
        "Reprioritization",
        "Dependency Impact",
    ]


def test_bas08_sparse_cached_fixtures_skip_grounding_check():
    """BAS-08 Part B/C: all 6 sparse cached fixtures trigger zero BAS-08 findings/retries."""
    import json
    from src.generators.scope_baseline.validator import (
        critique_table5_grounding,
        has_populated_table5_grounding,
    )

    cache_dir = Path("tests/fixtures/llm_cache")
    cache_files = []
    for candidate in sorted(cache_dir.glob("*.json")):
        payload = json.loads(candidate.read_text(encoding="utf-8"))
        if payload.get("schema_name") == "ScopeBaselineTable5Extraction":
            cache_files.append((candidate, payload))
    assert len(cache_files) == 6, f"Expected 6 cached Table 5 fixtures, found {len(cache_files)}"

    for cache_path, payload in cache_files:
        prompt_text = payload["prompt"]
        # Confirm fixture is indeed a sparse all-'None specified' baseline
        for field_label in (
            "- Authorized Scope: None specified",
            "- Target Platforms / Environments: None specified",
            "- Key Deliverables: None specified",
            "- Stated Exclusions & Out-of-Scope: None specified",
            "- Key Dependencies & Client Obligations: None specified",
        ):
            assert field_label in prompt_text, f"{cache_path.name} missing {field_label}"

        parsed = ScopeBaselineTable5Extraction.model_validate(payload["response"])
        sparse_baseline = StartupKitBaseline(
            project_name="Sparse Test Project",
            contract_type="Fixed Bid",
            charter=ProjectStartupCharter(
                project_name="Sparse Test Project",
                client_name="Sparse Client",
                contract_type="Fixed Bid",
            ),
            sow_interpretation=SOWInterpretationSummary(),
        )
        assert has_populated_table5_grounding(sparse_baseline) is False
        assert critique_table5_grounding(parsed.examples, sparse_baseline) == []

    # Sanity check: the very same sparse response IS flagged when run against a populated baseline
    populated = _create_sample_baseline("Fixed Bid")
    first_parsed = ScopeBaselineTable5Extraction.model_validate(cache_files[0][1]["response"])
    assert has_populated_table5_grounding(populated) is True
    assert len(critique_table5_grounding(first_parsed.examples, populated)) > 0


def test_htl_114_accepts_identifies_verb_and_rejects_wrong_role():
    """HTL-114 out-of-envelope check accepts natural trigger synonyms (e.g. 'identifies') used in real outputs."""
    from src.generators.scope_baseline.validator import _check_htl_114_role_attribution

    # Fixed Bid / Talent PM using 'identifies' (real Carrier Smart Home phrasing)
    assert _check_htl_114_role_attribution(
        classification="Expansion",
        text="The Talent PM identifies the request as out of envelope and routes it to the Delivery Manager and PMO Lead.",
        variant="Fixed Bid",
        target="table5",
        retryable=True,
        label="Table 5 'Expansion' resolution_and_governance",
    ) == []

    # Programmatic / Product Manager (Programmatic) using 'identifies'
    assert _check_htl_114_role_attribution(
        classification="Dependency Impact",
        text="The Product Manager (Programmatic) identifies the blocker and escalates to the Delivery Manager and PMO Lead.",
        variant="Programmatic",
        target="table5",
        retryable=True,
        label="Table 5 'Dependency Impact' resolution_and_governance",
    ) == []

    # Wrong role using 'identifies' must still be flagged
    wrong_findings = _check_htl_114_role_attribution(
        classification="Expansion",
        text="The Product Manager identifies the expansion and routes it to the Delivery Manager and PMO Lead.",
        variant="Fixed Bid",
        target="table5",
        retryable=True,
        label="Table 5 'Expansion' resolution_and_governance",
    )
    assert any(f.check_id == "HTL-114" and "product manager identifies" in f.message.lower() for f in wrong_findings)

    # Missing DM/PMO Lead routing must still be flagged
    unrouted_findings = _check_htl_114_role_attribution(
        classification="Dependency Impact",
        text="The Talent PM identifies the blocker and pauses work.",
        variant="Fixed Bid",
        target="table5",
        retryable=True,
        label="Table 5 'Dependency Impact' resolution_and_governance",
    )
    assert any(f.check_id == "HTL-114" and "delivery manager" in f.message.lower() for f in unrouted_findings)


def test_bas10_validate_commercial_guardrails_preserves_compliant_and_sanitizes_banned():
    """BAS-10 / CHK-06: validate_commercial_guardrails preserves compliant Fixed Bid text and sanitizes only banned/empty fields."""
    from src.llm.validation import validate_commercial_guardrails

    real_trigger = (
        "A Change Order is required for any change to scope, deliverables, acceptance criteria, "
        "schedule, fees, resources or assumptions, including work beyond December 31, 2026."
    )
    real_escalation = "Escalate to PMO Lead and Director upon milestone acceptance rejection or unapproved scope request."
    cg = CommercialGuardrail(
        contract_type_implication="Fixed-price milestone engagement covering Smart Home Mobile App.",
        billing_consumption_assumption="Milestone invoice issued after signed Deliverable Acceptance Form.",
        staffing_assumption="Dedicated engineering squad assigned for the engagement term.",
        commercial_exposure_note="Rework on rejected deliverables is performed at no additional fee.",
        approved_work_rule="Only SOW Deliverables DEL-01 through DEL-16 are authorized.",
        non_approved_work_rule="No out-of-scope work without a countersigned Change Order.",
        work_at_risk_rule="Work after December 31, 2026 requires a new agreement or Change Order.",
        change_control_trigger=real_trigger,
        change_order_route="Prepare on standard template and obtain signatures from both parties.",
        budget_baseline="Total fixed price $150,000 USD payable per milestone.",
        variance_indicator="Burn rate variance > 10% against monthly cap",  # BANNED: burn rate, 10%
        margin_risk_indicator="Medium",
        escalation_threshold=real_escalation,
    )
    baseline = StartupKitBaseline(
        project_name="Smart Home Mobile",
        contract_type="Fixed Bid",
        commercial_guardrails=cg,
    )
    findings = []
    validate_commercial_guardrails(baseline, findings)

    # Compliant extracted fields preserved verbatim
    assert cg.change_control_trigger == real_trigger
    assert cg.escalation_threshold == real_escalation
    assert cg.approved_work_rule == "Only SOW Deliverables DEL-01 through DEL-16 are authorized."
    assert cg.budget_baseline == "Total fixed price $150,000 USD payable per milestone."
    assert cg.margin_risk_indicator == "Medium"
    assert "client delay > 3 days" not in cg.change_control_trigger.lower()
    assert "milestone slip > 3 days" not in cg.escalation_threshold.lower()

    # Only the banned field was sanitized, with a CHK-06 repaired finding
    assert cg.variance_indicator == "Milestone acceptance gating without unapproved change orders."
    assert len(findings) == 1
    assert findings[0].invariant_id == "CHK-06"
    assert findings[0].severity == "repaired"
    assert "variance_indicator" in findings[0].message

    # Empty fields receive non-numeric Fixed Bid defaults (no fabricated > 3 days)
    empty_cg = CommercialGuardrail(
        contract_type_implication="",
        change_control_trigger="",
        escalation_threshold="",
        margin_risk_indicator="",
    )
    empty_baseline = StartupKitBaseline(
        project_name="Empty Guardrails",
        contract_type="Fixed Bid",
        commercial_guardrails=empty_cg,
    )
    empty_findings = []
    validate_commercial_guardrails(empty_baseline, empty_findings)
    # Default CommercialGuardrail().variance_indicator contains '5%' so it is repaired cleanly
    assert all(f.severity == "repaired" and f.invariant_id == "CHK-06" for f in empty_findings)
    assert empty_cg.change_control_trigger != ""
    assert "3 days" not in empty_cg.change_control_trigger
    assert "3 days" not in empty_cg.escalation_threshold
    assert empty_cg.margin_risk_indicator == "Low"


def test_bas10_tm_table3_wires_escalation_threshold_with_non_numeric_fallback():
    """BAS-10: Table 3 T&M Effort Burn & NTE Ceilings reads baseline.commercial_guardrails.escalation_threshold."""
    from src.generators.scope_baseline.templates import build_table3_decision_rules_rows

    # 1. Populated escalation_threshold is wired through verbatim
    custom_threshold = "Escalate when spend reaches the contractual notice cap defined in SOW Section 4.2."
    b_pop = _create_sample_baseline("Time and Materials")
    b_pop.commercial_guardrails.escalation_threshold = custom_threshold
    t3_pop = {r.control_dimension: r for r in build_table3_decision_rules_rows(b_pop, "Time and Materials")}
    assert t3_pop["Effort Burn & NTE Ceilings"].boundary_violation_trigger == custom_threshold

    # 2. Empty or [CONFIRMATION...] falls back to non-numeric language
    for raw in ("", "   ", "[CONFIRMATION REQUIRED]"):
        b_empty = _create_sample_baseline("Time and Materials")
        b_empty.commercial_guardrails.escalation_threshold = raw
        t3_empty = {r.control_dimension: r for r in build_table3_decision_rules_rows(b_empty, "Time and Materials")}
        trig = t3_empty["Effort Burn & NTE Ceilings"].boundary_violation_trigger
        assert "NTE" in trig
        assert ">10%" not in trig
        assert "80%" not in trig


@pytest.mark.parametrize("variant", ["Fixed Bid", "Time and Materials", "Programmatic"])
def test_bas10_no_unsourced_boilerplate_across_variants(variant: str):
    """BAS-10: Default Scope Baseline tables and Table 5 prompt contain none of the stripped unsourced literals."""
    from src.generators.scope_baseline.builder import COMMERCIAL_FRAMING_RULES

    baseline = _create_sample_baseline(variant)
    # Use default guardrails (no custom injected percentages)
    baseline.commercial_guardrails = CommercialGuardrail()
    doc_model = build_scope_baseline_document(baseline, llm_client=None)

    all_text_parts = [COMMERCIAL_FRAMING_RULES[variant]]
    # Check template-generated rows (skip Table 1 Rows 1-3/5 which echo fixture input strings like exclusions)
    r4 = doc_model.table1_summary[3]
    all_text_parts.extend([r4.dimension, r4.authorized_work, r4.excluded_scope])
    for r in doc_model.table2_change_matrix:
        all_text_parts.extend([r.classification, r.trigger_condition, r.governance_action, r.commercial_impact])
    for r in doc_model.table3_decision_rules:
        all_text_parts.extend([r.control_dimension, r.governing_rule, r.boundary_violation_trigger, r.commercial_control_route])
    for r in doc_model.table4_classification_guide:
        all_text_parts.extend([r.classification, r.operational_characteristics, r.budget_milestone_impact, r.approval_pathway])
    for e in doc_model.table5_examples:
        all_text_parts.extend([e.classification, e.scenario_description, e.analysis, e.resolution_and_governance])
    combined = "\n".join(all_text_parts)

    for forbidden in ("24/7", "2 sprints", "80% NTE", ">10%", "monthly burn forecast", "> 5 days", "client delay > 3 days"):
        assert forbidden.lower() not in combined.lower(), (
            f"Found stripped unsourced boilerplate {forbidden!r} in {variant} Scope Baseline"
        )


@pytest.mark.parametrize("variant", ["Fixed Bid", "Time and Materials", "Programmatic"])
def test_bas10_table3_nte_row_no_percentage_literal(variant: str):
    """BAS-10 follow-up: Table 3 'Effort Burn & NTE Ceilings' emits no numeric percentage literal with default/empty guardrails."""
    import re
    from src.generators.scope_baseline.templates import build_table3_decision_rules_rows
    from src.llm.prompts import COMMERCIAL_GUARDRAILS_PROMPT

    pct_pattern = re.compile(r"\d+(?:\s*[-–]\s*\d+)?\s*%")

    for raw in ("", "   ", "[CONFIRMATION REQUIRED]", None):
        baseline = _create_sample_baseline(variant)
        if raw is None:
            baseline.commercial_guardrails = CommercialGuardrail()
        else:
            baseline.commercial_guardrails = CommercialGuardrail(escalation_threshold=raw)

        t3_map = {r.control_dimension: r for r in build_table3_decision_rules_rows(baseline, variant)}
        nte_row = t3_map.get("Effort Burn & NTE Ceilings")
        if nte_row is None:
            continue
        row_text = " ".join([
            nte_row.control_dimension,
            nte_row.governing_rule,
            nte_row.boundary_violation_trigger,
            nte_row.commercial_control_route,
        ])
        assert not pct_pattern.search(row_text), (
            f"Unexpected percentage literal in {variant} Table 3 NTE row: {row_text!r}"
        )

    assert "do not invent numeric percentage thresholds" in COMMERCIAL_GUARDRAILS_PROMPT.lower()
