"""BAS-05 regression tests against checked-in golden Scope Baseline oracles."""

import difflib
import zipfile
from pathlib import Path
from unittest.mock import patch

import docx
import pytest

import src.generators.scope_baseline as scope_baseline
from tests.test_htl_115 import _create_mock_baseline
from tests.test_scope_baseline_generator import _create_sample_baseline

ORACLE_DIR = Path(__file__).resolve().parent / "oracles" / "scope_baseline"

ORACLE_CASES = [
    ("fixed_bid", "Fixed Bid", lambda: _create_sample_baseline("Fixed Bid")),
    (
        "time_and_materials",
        "Time and Materials",
        lambda: _create_sample_baseline("Time and Materials"),
    ),
    ("programmatic", "Programmatic", lambda: _create_mock_baseline("Programmatic")),
]


def _extract_docx_text(path: Path) -> list[str]:
    document = docx.Document(path)
    lines = [f"P[{idx}]: {p.text}" for idx, p in enumerate(document.paragraphs)]
    for t_idx, table in enumerate(document.tables):
        for r_idx, row in enumerate(table.rows):
            cells = [cell.text for cell in row.cells]
            lines.append(f"T[{t_idx}]R[{r_idx}]: {cells!r}")
    return lines


@pytest.mark.parametrize(
    ("oracle_name", "expected_variant", "baseline_factory"),
    ORACLE_CASES,
    ids=[case[0] for case in ORACLE_CASES],
)
def test_scope_baseline_matches_golden_oracle(
    tmp_path: Path,
    oracle_name: str,
    expected_variant: str,
    baseline_factory,
):
    """Regenerated deterministic Scope Baseline model and DOCX must match the golden oracle.

    Raw .docx archive bytes are not identical across runs solely because python-docx/zipfile
    stamps each ZIP entry header with the current local date_time. Every uncompressed member
    inside the archive (including word/document.xml, styles, and docProps/core.xml) is
    byte-for-byte identical, so we compare:
      1. Exact ScopeBaselineDocument JSON serialization.
      2. Exact extracted paragraph and table text (readable diff on content drift).
      3. Exact ZIP member names and uncompressed member bytes (ignoring only ZIP timestamps).
    """
    oracle_json_path = ORACLE_DIR / f"{oracle_name}.json"
    oracle_docx_path = ORACLE_DIR / f"{oracle_name}.docx"
    assert oracle_json_path.is_file(), f"Missing golden JSON oracle: {oracle_json_path}"
    assert oracle_docx_path.is_file(), f"Missing golden DOCX oracle: {oracle_docx_path}"

    baseline = baseline_factory()
    real_writer = scope_baseline.write_scope_baseline_docx
    captured_models = []

    def _capture_and_write(model, target_path):
        captured_models.append(model)
        return real_writer(model, target_path)

    with patch.object(
        scope_baseline,
        "write_scope_baseline_docx",
        side_effect=_capture_and_write,
    ):
        result = scope_baseline.export_scope_baseline(
            baseline,
            tmp_path,
            llm_client=None,
        )

    assert result.variant == expected_variant
    assert len(captured_models) == 1

    # 1. Exact pre-render ScopeBaselineDocument JSON match.
    actual_json = captured_models[0].model_dump_json(indent=2)
    expected_json = oracle_json_path.read_text(encoding="utf-8")
    if actual_json != expected_json:
        diff = "".join(
            difflib.unified_diff(
                expected_json.splitlines(keepends=True),
                actual_json.splitlines(keepends=True),
                fromfile=str(oracle_json_path),
                tofile=f"generated/{oracle_name}.json",
            )
        )
        pytest.fail(f"Model JSON does not match golden oracle:\n{diff}")

    # 2. Exact extracted DOCX paragraph and table text match.
    expected_text = _extract_docx_text(oracle_docx_path)
    actual_text = _extract_docx_text(result.file_path)
    if actual_text != expected_text:
        diff = "".join(
            difflib.unified_diff(
                [line + "\n" for line in expected_text],
                [line + "\n" for line in actual_text],
                fromfile=str(oracle_docx_path),
                tofile=str(result.file_path),
            )
        )
        pytest.fail(f"DOCX text does not match golden oracle:\n{diff}")

    # 3. Exact uncompressed ZIP member bytes (tolerates only ZIP entry date_time headers).
    with zipfile.ZipFile(oracle_docx_path) as expected_zip, zipfile.ZipFile(
        result.file_path
    ) as actual_zip:
        expected_members = sorted(expected_zip.namelist())
        actual_members = sorted(actual_zip.namelist())
        assert actual_members == expected_members, (
            f"DOCX ZIP member list mismatch for {oracle_name}"
        )
        for member in expected_members:
            assert actual_zip.read(member) == expected_zip.read(member), (
                f"DOCX ZIP member content mismatch for {oracle_name}: {member}"
            )

    # 4. BAS-01/BAS-02/BAS-03: Golden oracle passes full self-critique and rendered-.docx parity
    # (ignoring only intentionally dropped commercial Table 5 row counts).
    critique_findings = scope_baseline.critique_scope_baseline_document(
        captured_models[0],
        baseline=baseline,
    )
    if len(captured_models[0].table5_examples) < 4:
        critique_findings = [
            f
            for f in critique_findings
            if not (
                f.target == "table5"
                and ("must have exactly 4 examples" in f.message or "classifications mismatch" in f.message)
            )
        ]
    assert critique_findings == [], f"Unexpected critique findings for {oracle_name}: {critique_findings}"
    parity_findings = scope_baseline.validate_rendered_scope_baseline_docx(
        captured_models[0],
        result.file_path,
    )
    assert parity_findings == [], f"Unexpected DOCX parity findings for {oracle_name}: {parity_findings}"


def _valid_fixed_bid_table5():
    from src.generators.scope_baseline.models import (
        PracticalDecisionExample,
        ScopeBaselineTable5Extraction,
    )

    return ScopeBaselineTable5Extraction(
        examples=[
            PracticalDecisionExample(
                classification="Clarification",
                scenario_description="Refining column naming convention in Architecture Blueprint (DEL-01).",
                analysis="Minor formatting refinement inside the contracted deliverable boundary.",
                resolution_and_governance="Talent PM leads resolution (Delivery Manager supporting); logged in Decision Log with zero cost impact.",
            ),
            PracticalDecisionExample(
                classification="Reprioritization",
                scenario_description="Swapping two equal-effort validation checks in Pipeline MVP (DEL-02).",
                analysis="Equivalent effort trade-off inside authorized milestone envelope.",
                resolution_and_governance="Talent PM leads trade-off with Client Lead (Delivery Manager supporting); logged in Decision Log with no milestone date change.",
            ),
            PracticalDecisionExample(
                classification="Expansion",
                scenario_description="Client requests Custom Reporting Portal outside contracted scope.",
                analysis="New functional scope beyond fixed fee deliverable boundaries.",
                resolution_and_governance="Talent PM triggers event; routed to Delivery Manager and PMO Lead to draft formal Change Order for client sign-off.",
            ),
            PracticalDecisionExample(
                classification="Dependency Impact",
                scenario_description="Client cloud VPC access and IAM roles delayed by 5 business days.",
                analysis="Client prerequisite blocks milestone verification.",
                resolution_and_governance="Talent PM triggers blocker; routed to Delivery Manager and PMO Lead to enact day-for-day Schedule Relief.",
            ),
        ]
    )


def test_config_max_scope_baseline_retries_defaults_to_two():
    from src.config import config

    assert config.max_scope_baseline_retries == 2


def test_programmatic_table3_not_to_exceed_no_false_positive():
    """Programmatic Table 3 helper 'not-to-exceed operational ceiling' still exists cleanly; doc omits Table 3."""
    from src.generators.scope_baseline.templates import build_table3_decision_rules_rows

    baseline = _create_mock_baseline("Programmatic")
    t3_rows = build_table3_decision_rules_rows(baseline, "Programmatic")
    t3_row = next(r for r in t3_rows if r.control_dimension == "Effort Burn & NTE Ceilings")
    assert "not-to-exceed operational ceiling" in t3_row.governing_rule.lower()
    doc_model = scope_baseline.build_scope_baseline_document(baseline, llm_client=None)
    assert doc_model.table3_decision_rules == []
    findings = scope_baseline.critique_scope_baseline_document(doc_model, baseline=baseline)
    assert findings == []


def test_bas01_field_by_field_approved_facts_grounding(tmp_path: Path):
    """BAS-01: every approved deliverable, exclusion, dependency, and obligation appears in Table 1 and rendered .docx."""
    baseline = _create_sample_baseline("Fixed Bid")
    result = scope_baseline.export_scope_baseline(baseline, tmp_path, llm_client=None)
    doc_model = scope_baseline.build_scope_baseline_document(baseline, llm_client=None)

    t1_map = {r.dimension: r for r in doc_model.table1_summary}
    r1_excl = t1_map["Engagement Objective & Purpose"].excluded_scope
    r3_auth = t1_map["Authorized Deliverables & Work Streams"].authorized_work
    r5_auth = t1_map["Operating Assumptions & Dependencies"].authorized_work

    for d in baseline.deliverables:
        assert d.id in r3_auth and d.name in r3_auth
    for dep in baseline.dependencies_assumptions:
        assert dep.id in r5_auth and dep.description in r5_auth
    for cob in baseline.sow_interpretation.customer_obligations:
        assert cob in r5_auth
    for excl in baseline.charter.exclusions:
        assert excl in r1_excl

    # Confirm zero grounding/critique/parity findings (excluding intentionally dropped commercial Table 5 row)
    critique = [
        f
        for f in scope_baseline.critique_scope_baseline_document(doc_model, baseline=baseline)
        if not (
            f.target == "table5"
            and ("must have exactly 4 examples" in f.message or "classifications mismatch" in f.message)
        )
    ]
    assert critique == []
    assert scope_baseline.validate_rendered_scope_baseline_docx(doc_model, result.file_path) == []

    # Mutate Table 1 to drop an approved deliverable -> BAS-01 non-retryable finding
    corrupted = doc_model.model_copy(deep=True)
    corrupted.table1_summary[2].authorized_work = "• DEL-01: Architecture Blueprint"
    missing_findings = scope_baseline.critique_scope_baseline_document(corrupted, baseline=baseline)
    assert any(f.check_id == "BAS-01" and not f.retryable and "DEL-02" in f.message for f in missing_findings)


def test_bas02_corrupted_docx_dropped_section_and_misformatted_cell_blocked(tmp_path: Path):
    """BAS-02: dropped section or misformatted cell in rendered .docx must fail closed."""
    baseline = _create_sample_baseline("Fixed Bid")
    doc_model = scope_baseline.build_scope_baseline_document(baseline, llm_client=None)
    clean_path = tmp_path / "clean.docx"
    scope_baseline.write_scope_baseline_docx(doc_model, clean_path)
    assert scope_baseline.validate_rendered_scope_baseline_docx(doc_model, clean_path) == []

    # 1. Corrupt rendered .docx by removing a required section heading
    dropped_heading_path = tmp_path / "dropped_heading.docx"
    rendered = docx.Document(str(clean_path))
    for p in rendered.paragraphs:
        if "3. Scope Classification Guide" in p.text:
            p.text = ""
    rendered.save(str(dropped_heading_path))
    heading_findings = scope_baseline.validate_rendered_scope_baseline_docx(doc_model, dropped_heading_path)
    assert any(f.check_id == "DOCX-PARITY" and "3. Scope Classification Guide" in f.message for f in heading_findings)

    # 2. Corrupt rendered .docx by altering a Table 1 cell value
    bad_cell_path = tmp_path / "bad_cell.docx"
    rendered2 = docx.Document(str(clean_path))
    rendered2.tables[1].rows[3].cells[1].text = "CORRUPTED FIELD VALUE"
    rendered2.save(str(bad_cell_path))
    cell_findings = scope_baseline.validate_rendered_scope_baseline_docx(doc_model, bad_cell_path)
    assert any(f.check_id == "DOCX-PARITY" and "Table 1" in f.message for f in cell_findings)

    # 3. export_scope_baseline must delete corrupt output and raise ScopeBaselineCritiqueError
    real_writer = scope_baseline.write_scope_baseline_docx

    def _corrupting_writer(model, target_path):
        written = real_writer(model, target_path)
        corrupt_doc = docx.Document(str(written))
        corrupt_doc.tables[1].rows[3].cells[1].text = "SILENTLY CORRUPTED"
        corrupt_doc.save(str(written))
        return written

    with patch.object(scope_baseline, "write_scope_baseline_docx", side_effect=_corrupting_writer):
        with pytest.raises(scope_baseline.ScopeBaselineCritiqueError) as exc_info:
            scope_baseline.export_scope_baseline(baseline, tmp_path / "blocked_export", llm_client=None)
    assert any(f.check_id == "DOCX-PARITY" for f in exc_info.value.findings)
    assert list((tmp_path / "blocked_export").glob("*.docx")) == []


def test_bas02_deterministic_table_defect_never_retries_llm():
    """Tables 1-4 findings must block immediately with zero LLM retries."""
    baseline = _create_sample_baseline("Fixed Bid")
    llm_calls = []

    class CountingLLM:
        def generate_structured(self, prompt, schema, system_prompt=None):
            llm_calls.append(prompt)
            return _valid_fixed_bid_table5()

    import src.generators.scope_baseline.builder as sb_builder
    real_t2 = sb_builder.build_table2_change_matrix_rows

    def _bad_t2(b, variant):
        rows = real_t2(b, variant)
        rows[0].governance_action = "TBD"  # deterministic placeholder bug
        return rows

    with patch.object(sb_builder, "build_table2_change_matrix_rows", side_effect=_bad_t2):
        with pytest.raises(scope_baseline.ScopeBaselineCritiqueError) as exc_info:
            scope_baseline.build_scope_baseline_document(baseline, llm_client=CountingLLM(), max_retries=2)

    assert len(llm_calls) == 0, "Deterministic Table 1-4 defect must not trigger Table 5 LLM calls/retries"
    assert any(f.target == "table2" and not f.retryable for f in exc_info.value.findings)


def test_table5_retry_appends_critique_feedback_and_succeeds():
    """Table 5 retries with critique feedback appended to the prompt and succeeds when fixed."""
    baseline = _create_sample_baseline("Fixed Bid")
    prompts_seen = []

    class SelfCorrectingLLM:
        def generate_structured(self, prompt, schema, system_prompt=None):
            prompts_seen.append(prompt)
            if len(prompts_seen) == 1:
                bad = _valid_fixed_bid_table5()
                # Inject banned T&M term + HTL-114 violation in Fixed Bid
                bad.examples[0].resolution_and_governance = (
                    "Approved by Delivery Manager; track hourly burn against NTE ceiling."
                )
                return bad
            return _valid_fixed_bid_table5()

    doc_model = scope_baseline.build_scope_baseline_document(
        baseline,
        llm_client=SelfCorrectingLLM(),
        max_retries=2,
    )
    assert len(prompts_seen) == 2
    assert "CRITIQUE FEEDBACK FROM PREVIOUS ATTEMPT" in prompts_seen[1]
    assert "NTE" in prompts_seen[1] or "COMMERCIAL-TERM" in prompts_seen[1]
    assert "HTL-114" in prompts_seen[1]
    remaining_critique = [
        f
        for f in scope_baseline.critique_scope_baseline_document(doc_model, baseline=baseline)
        if not (
            f.target == "table5"
            and ("must have exactly 4 examples" in f.message or "classifications mismatch" in f.message)
        )
    ]
    assert remaining_critique == []


def test_table5_retry_exhaustion_blocks_instead_of_silent_fallback():
    """When Table 5 exhausts retries, it must block and surface findings instead of silently falling back."""
    baseline = _create_sample_baseline("Fixed Bid")
    calls = []

    class AlwaysBadLLM:
        def generate_structured(self, prompt, schema, system_prompt=None):
            calls.append(prompt)
            bad = _valid_fixed_bid_table5()
            bad.examples[0].resolution_and_governance = "Hourly burn tracked against NTE ceiling."
            return bad

    import src.generators.scope_baseline.builder as sb_builder

    with patch.object(sb_builder, "build_table5_fallback_examples") as mock_fallback:
        with pytest.raises(scope_baseline.ScopeBaselineCritiqueError) as exc_info:
            scope_baseline.build_scope_baseline_document(
                baseline,
                llm_client=AlwaysBadLLM(),
                max_retries=2,
            )

    assert len(calls) == 3  # initial attempt + 2 retries
    mock_fallback.assert_not_called()
    assert exc_info.value.attempts == 2
    assert any("still unresolved after 2 Table 5 retries" in note for note in exc_info.value.escalation_notes)


def test_cross_table_conflicts_retryable_when_table5_at_fault():
    """Cross-table scope/exclusion and threshold contradictions attributable to Table 5 are retryable."""
    # 1. Fixed Bid Table 5 treating Table 1 excluded item as in-envelope
    fb_baseline = _create_sample_baseline("Fixed Bid")
    fb_doc = scope_baseline.build_scope_baseline_document(fb_baseline, llm_client=None)
    bad_examples = _valid_fixed_bid_table5().examples
    bad_examples[0].scenario_description = "Client requests Custom Reporting Portal tweak."

    fb_findings = scope_baseline.critique_table5_examples(
        bad_examples,
        "Fixed Bid",
        doc_model=fb_doc,
        baseline=fb_baseline,
    )
    assert any(f.check_id == "CROSS-TABLE" and f.retryable and "Custom Reporting Portal" in f.message for f in fb_findings)

    # 2. Programmatic Table 5 contradicting an explicit Table 3 '>= 2 sprints' ready backlog threshold (when populated)
    from src.generators.scope_baseline.models import DecisionRuleControlRow

    prog_baseline = _create_mock_baseline("Programmatic")
    prog_doc = scope_baseline.build_scope_baseline_document(prog_baseline, llm_client=None)
    prog_doc.table3_decision_rules = [
        DecisionRuleControlRow(
            control_dimension="Core Dependency Health",
            governing_rule="Client PO maintains a continuously-ready backlog (>= 2 sprints of Definition-of-Ready stories) and timely reviews.",
            boundary_violation_trigger="Ready backlog falls below 2 sprints.",
            commercial_control_route="Product Manager pivots team; Delivery Manager and PMO Lead issue dependency notice.",
        )
    ]
    prog_examples = [e.model_copy(deep=True) for e in prog_doc.table5_examples]
    prog_examples[3].analysis = "Breaches the dependency to maintain 1 sprint of ready backlog."
    prog_findings = scope_baseline.critique_table5_examples(
        prog_examples,
        "Programmatic",
        doc_model=prog_doc,
        baseline=prog_baseline,
    )
    assert any(f.check_id == "CROSS-TABLE" and f.retryable and "2 sprints" in f.message for f in prog_findings)
