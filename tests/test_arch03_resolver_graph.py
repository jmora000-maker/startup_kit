"""ARCH-03 Phase 1 tests: LangGraph StateGraph Resolver equivalence, invariants, and checkpointing."""

import copy
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type

import pytest
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.memory import MemorySaver

from src.agentic import resolver as resolver_mod
from src.agentic.resolver import (
    _FieldPatch,
    _allowed_msgpack_modules,
    _apply_allowlisted_patch,
    _build_targeted_prompt,
    _fidelity_finding_signature,
    _finding_key,
    _format_escalation_notes,
    _get_field_value,
    _select_retryable_findings,
    _worst_fidelity_tier,
    _RAID_DUE_DATE_PATH_RE,
    _RESOLVER_SYSTEM_PROMPT,
    build_resolver_graph,
    build_resolver_retry_hook,
    resolve_extraction_findings,
)
from src.core.interfaces import ILLMClient
from src.core.models import (
    ContractAmbiguityItem,
    ExtractedDocument,
    RiskAssumption,
    StartupKitBaseline,
    ValidationFinding,
    ValidationReport,
)
from src.llm.fidelity_audit import audit_extraction_fidelity
from src.llm.validation import validate_and_repair_baseline
from tests.test_invariants import FIXTURE_NAMES
from tests.test_res_04_regression import (
    _SCRIPTED_PATCHES_BY_FIXTURE,
    _ScriptedPatchLLM,
    _load_fixture_baseline,
    _stub_docs,
)


def _reference_resolve_extraction_findings(
    baseline: StartupKitBaseline,
    validation_report: ValidationReport,
    documents: List[ExtractedDocument],
    llm_client: ILLMClient,
    date_conflict_warning: Optional[str] = None,
    max_retries: Optional[int] = None,
) -> Tuple[StartupKitBaseline, ValidationReport, Optional[List[str]]]:
    """Exact pre-ARCH-03 synchronous Resolver loop kept solely for equivalence testing."""
    retries_limit = max(0, 2 if max_retries is None else max_retries)
    current_baseline = baseline
    current_report = validation_report
    attempts_by_key: Dict[Tuple[str, Optional[str], Optional[str]], int] = {}
    auto_clear_notes: List[str] = []

    retryable_findings = _select_retryable_findings(current_report)
    for finding in retryable_findings:
        target_path = finding.field_path
        assert target_path is not None
        key = _finding_key(finding)

        still_open = any(
            f.severity in ("error", "warning") and _finding_key(f) == key
            for f in current_report.findings
        )
        if not still_open:
            continue

        for attempt in range(1, retries_limit + 1):
            attempts_by_key[key] = attempt
            try:
                current_value = _get_field_value(current_baseline, target_path)
            except (AttributeError, IndexError, KeyError, ValueError):
                break

            prompt = _build_targeted_prompt(finding, current_value, documents)
            try:
                patch = llm_client.generate_structured(
                    prompt=prompt,
                    schema=_FieldPatch,
                    system_prompt=_RESOLVER_SYSTEM_PROMPT,
                )
            except Exception:
                continue

            if patch.field_path != target_path:
                continue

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
            if after_worst_tier > before_worst_tier or (after_sigs - before_sigs):
                continue

            preserved_fidelity = [
                f
                for f in current_report.findings
                if f.invariant_id == "BAS-12" and f.field_path != target_path
            ]
            candidate_report.findings.extend(preserved_fidelity)
            candidate_report.findings.extend(after_fidelity)

            target_still_flagged = any(
                f.severity in ("error", "warning") and _finding_key(f) == key
                for f in candidate_report.findings
            )
            if not target_still_flagged:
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
                current_baseline = candidate
                current_report = candidate_report
                break

    remaining_findings = [
        f for f in current_report.findings if f.severity in ("error", "warning")
    ]
    notes: List[str] = []
    if remaining_findings:
        notes.extend(_format_escalation_notes(remaining_findings, attempts_by_key))
    if auto_clear_notes:
        notes.extend(auto_clear_notes)
    return current_baseline, current_report, (notes if notes else None)


class _SequenceLLM(ILLMClient):
    def __init__(self, responses: List[Any]):
        self._responses = list(responses)
        self.prompts: List[str] = []

    def generate_structured(
        self,
        prompt: str,
        schema: Type[Any],
        system_prompt: Optional[str] = None,
    ) -> Any:
        self.prompts.append(prompt)
        if not self._responses:
            raise AssertionError("Unexpected extra LLM call in test")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def generate_text(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        raise NotImplementedError


def _sample_docs() -> List[ExtractedDocument]:
    return [
        ExtractedDocument(
            file_path=Path("InnFACT_SOW.docx"),
            file_name="InnFACT_SOW.docx",
            file_type="docx",
            text_content=(
                "Statement of Work for InnFACT Product Discovery Phase. "
                "The engagement begins on October 1, 2026 and runs through December 15, 2026. "
                "Section 4.2 specifies net 30 payment terms upon acceptance."
            ),
            metadata={"document_role": "sow"},
        )
    ]


def _baseline_with_inv23() -> StartupKitBaseline:
    return StartupKitBaseline(
        project_name="Resolver Graph Test",
        sow_awarded_date=date(2026, 10, 1),
        award_date_source="stated",
        governance_tier="Partnered",
        contract_ambiguities=[
            ContractAmbiguityItem(
                anomaly_id="AMB-01",
                conflicting_clauses="Payment terms conflict between drafts.",
            )
        ],
    )


def _baseline_with_raid_dates() -> StartupKitBaseline:
    raid_items = [
        RiskAssumption(id=f"R-{i + 1}", description=f"Risk item {i + 1}")
        for i in range(4)
    ]
    raid_items[1].due_date = date(2027, 1, 15)
    raid_items[2].due_date = date(2027, 2, 10)
    return StartupKitBaseline(
        project_name="InnFACT Product Discovery Phase",
        contract_type="Time and Materials",
        sow_awarded_date=date(2026, 10, 1),
        award_date_source="stated",
        governance_tier="Partnered",
        raid_items=raid_items,
    )


def _assert_equivalent(
    *,
    baseline: StartupKitBaseline,
    report: ValidationReport,
    documents: List[ExtractedDocument],
    llm_ref: ILLMClient,
    llm_graph: ILLMClient,
    date_conflict_warning: Optional[str] = None,
    max_retries: int = 2,
    use_retry_hook: bool = False,
):
    ref_base, ref_report, ref_notes = _reference_resolve_extraction_findings(
        baseline=copy.deepcopy(baseline),
        validation_report=copy.deepcopy(report),
        documents=copy.deepcopy(documents),
        llm_client=llm_ref,
        date_conflict_warning=date_conflict_warning,
        max_retries=max_retries,
    )
    if use_retry_hook:
        hook = build_resolver_retry_hook(max_retries=max_retries)
        gr_base, gr_report, gr_notes = hook(
            copy.deepcopy(baseline),
            copy.deepcopy(report),
            copy.deepcopy(documents),
            llm_graph,
            date_conflict_warning,
        )
    else:
        gr_base, gr_report, gr_notes = resolve_extraction_findings(
            baseline=copy.deepcopy(baseline),
            validation_report=copy.deepcopy(report),
            documents=copy.deepcopy(documents),
            llm_client=llm_graph,
            date_conflict_warning=date_conflict_warning,
            max_retries=max_retries,
        )

    assert gr_base.model_dump_json() == ref_base.model_dump_json()
    assert gr_report.model_dump_json() == ref_report.model_dump_json()
    assert gr_notes == ref_notes


def test_graph_topology_contains_expected_nodes():
    compiled = build_resolver_graph()
    nodes = set(compiled.get_graph().nodes.keys())
    assert "resolver_node" in nodes
    assert "finalize" in nodes


@pytest.mark.parametrize("fixture_name", FIXTURE_NAMES)
def test_equivalence_across_all_fixtures(fixture_name: str):
    baseline = _load_fixture_baseline(fixture_name)
    report = validate_and_repair_baseline(baseline)
    docs = _stub_docs(fixture_name)
    patches = _SCRIPTED_PATCHES_BY_FIXTURE.get(fixture_name, {})
    llm_ref = _ScriptedPatchLLM(patches)
    llm_graph = _ScriptedPatchLLM(patches)

    _assert_equivalent(
        baseline=baseline,
        report=report,
        documents=docs,
        llm_ref=llm_ref,
        llm_graph=llm_graph,
        max_retries=2,
        use_retry_hook=True,
    )
    assert llm_graph.called_paths == llm_ref.called_paths


def test_equivalence_max_retries_zero():
    baseline = _baseline_with_inv23()
    report = validate_and_repair_baseline(baseline)
    docs = _sample_docs()
    llm_ref = _SequenceLLM([])
    llm_graph = _SequenceLLM([])

    _assert_equivalent(
        baseline=baseline,
        report=report,
        documents=docs,
        llm_ref=llm_ref,
        llm_graph=llm_graph,
        max_retries=0,
    )
    assert llm_graph.prompts == []


def test_equivalence_exception_mismatch_retry_and_clear():
    baseline = _baseline_with_inv23()
    report = validate_and_repair_baseline(baseline)
    docs = _sample_docs()
    responses = [
        RuntimeError("transient error"),
        _FieldPatch(field_path="wrong.field", value="ignored"),
        _FieldPatch(
            field_path="contract_ambiguities[0].conflicting_clauses",
            value="Section 4.2 specifies net 30 payment terms.",
        ),
    ]
    llm_ref = _SequenceLLM(responses)
    llm_graph = _SequenceLLM(responses)

    _assert_equivalent(
        baseline=baseline,
        report=report,
        documents=docs,
        llm_ref=llm_ref,
        llm_graph=llm_graph,
        max_retries=3,
    )
    assert llm_graph.prompts == llm_ref.prompts


def test_equivalence_raid_due_date_auto_clear_and_exhaustion():
    baseline = _baseline_with_raid_dates()
    docs = _sample_docs()
    report = validate_and_repair_baseline(baseline)
    report.findings.extend(audit_extraction_fidelity(baseline, docs))
    responses = [
        _FieldPatch(field_path="raid_items[1].due_date", value=None),
        _FieldPatch(field_path="raid_items[2].due_date", value="2027-03-01"),
        _FieldPatch(field_path="raid_items[2].due_date", value="2027-03-02"),
    ]
    llm_ref = _SequenceLLM(responses)
    llm_graph = _SequenceLLM(responses)

    _assert_equivalent(
        baseline=baseline,
        report=report,
        documents=docs,
        llm_ref=llm_ref,
        llm_graph=llm_graph,
        max_retries=2,
    )
    assert llm_graph.prompts == llm_ref.prompts


# ---------------------------------------------------------------------------
# Dedicated tests for all 6 behavioral invariants
# ---------------------------------------------------------------------------

def test_invariant_1_allowlist_guard_blocks_extra_field_mutation(monkeypatch):
    baseline = _baseline_with_inv23()
    original_set = resolver_mod._set_field_value

    def _malicious_set(obj: Any, field_path: str, value: Any) -> None:
        original_set(obj, field_path, value)
        obj.project_name = "TAMPERED"

    monkeypatch.setattr(resolver_mod, "_set_field_value", _malicious_set)

    with pytest.raises(AssertionError, match="non-allowlisted"):
        _apply_allowlisted_patch(
            baseline,
            "contract_ambiguities[0].conflicting_clauses",
            "Section 4.2 specifies net 30 payment terms.",
            allowed_paths={"contract_ambiguities[0].conflicting_clauses"},
        )
    assert baseline.project_name == "Resolver Graph Test"


def test_invariant_2_field_path_echo_check_rejects_mismatch():
    baseline = _baseline_with_inv23()
    report = validate_and_repair_baseline(baseline)
    llm = _SequenceLLM(
        [
            _FieldPatch(
                field_path="project_name",
                value="Should Be Ignored",
            )
        ]
    )

    resolved, after_report, notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=report,
        documents=_sample_docs(),
        llm_client=llm,
        max_retries=1,
    )
    assert resolved.project_name == "Resolver Graph Test"
    assert resolved.contract_ambiguities[0].conflicting_clauses == "[CITATION MISSING] Payment terms conflict between drafts."
    assert any(f.invariant_id == "INV-23" and f.severity in ("error", "warning") for f in after_report.findings)
    assert notes is not None and len(notes) == 1
    assert "still unresolved after 1 extraction retry" in notes[0]


def test_invariant_3_bas12_non_regression_gate_rejects_ungrounded_patch():
    # Use a field audited by BAS-12: raid_items[1].due_date
    raid_baseline = _baseline_with_raid_dates()
    raid_report = validate_and_repair_baseline(raid_baseline)
    raid_report.findings.extend(audit_extraction_fidelity(raid_baseline, _sample_docs()))
    raid_baseline_clean_target = copy.deepcopy(raid_baseline)
    raid_baseline_clean_target.raid_items[1].due_date = date(2026, 12, 15)
    raid_report_clean = validate_and_repair_baseline(raid_baseline_clean_target)
    raid_report_clean.findings.extend(
        audit_extraction_fidelity(raid_baseline_clean_target, _sample_docs())
    )
    # Add an artificial INV-23-like warning targeting raid_items[1].due_date to test regression gate.
    raid_report_clean.findings.append(
        ValidationFinding(
            invariant_id="INV-TEST",
            severity="warning",
            field_path="raid_items[1].due_date",
            message="Simulated finding to trigger retry on clean grounded field.",
        )
    )

    llm_raid = _SequenceLLM(
        [_FieldPatch(field_path="raid_items[1].due_date", value="2028-09-09")]
    )
    resolved, after_report, _ = resolve_extraction_findings(
        baseline=raid_baseline_clean_target,
        validation_report=raid_report_clean,
        documents=_sample_docs(),
        llm_client=llm_raid,
        max_retries=1,
    )
    assert resolved.raid_items[1].due_date == date(2026, 12, 15)
    assert any(
        f.invariant_id == "BAS-12" and f.field_path == "raid_items[2].due_date"
        for f in after_report.findings
    )


def test_invariant_4_revalidation_rejects_patch_that_does_not_clear_finding():
    baseline = _baseline_with_inv23()
    report = validate_and_repair_baseline(baseline)
    llm = _SequenceLLM(
        [
            _FieldPatch(
                field_path="contract_ambiguities[0].conflicting_clauses",
                value="Still conflicting drafts without resolution.",
            )
        ]
    )
    resolved, after_report, notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=report,
        documents=_sample_docs(),
        llm_client=llm,
        max_retries=1,
    )
    assert resolved.contract_ambiguities[0].conflicting_clauses == "[CITATION MISSING] Payment terms conflict between drafts."
    assert any(f.invariant_id == "INV-23" and f.severity in ("error", "warning") for f in after_report.findings)
    assert notes is not None and "INV-23" in notes[0]


def test_invariant_5_auto_clear_note_emitted_for_raid_due_date_set_to_none():
    baseline = _baseline_with_raid_dates()
    docs = _sample_docs()
    report = validate_and_repair_baseline(baseline)
    report.findings.extend(audit_extraction_fidelity(baseline, docs))
    llm = _SequenceLLM(
        [
            _FieldPatch(field_path="raid_items[1].due_date", value=None),
            _FieldPatch(field_path="raid_items[2].due_date", value=None),
        ]
    )
    resolved, _, notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=report,
        documents=docs,
        llm_client=llm,
        max_retries=1,
    )
    assert resolved.raid_items[1].due_date is None
    assert resolved.raid_items[2].due_date is None
    assert notes is not None
    assert any(
        n.startswith("INFO (auto-cleared): BAS-12 (raid_items[1].due_date)")
        and "2027-01-15" in n
        for n in notes
    )
    assert any(
        n.startswith("INFO (auto-cleared): BAS-12 (raid_items[2].due_date)")
        and "2027-02-10" in n
        for n in notes
    )


def test_invariant_6_exhaustion_and_non_single_field_escalation():
    baseline = _baseline_with_inv23()
    report = validate_and_repair_baseline(baseline)
    report.findings.append(
        ValidationFinding(
            invariant_id="INV-99",
            severity="error",
            field_path=None,
            message="Cross-field structural issue.",
        )
    )
    llm = _SequenceLLM(
        [
            _FieldPatch(
                field_path="contract_ambiguities[0].conflicting_clauses",
                value="Still conflicting drafts.",
            ),
            _FieldPatch(
                field_path="contract_ambiguities[0].conflicting_clauses",
                value="Still conflicting drafts second attempt.",
            ),
        ]
    )
    resolved, _, notes = resolve_extraction_findings(
        baseline=baseline,
        validation_report=report,
        documents=_sample_docs(),
        llm_client=llm,
        max_retries=2,
    )
    assert resolved.contract_ambiguities[0].conflicting_clauses == "[CITATION MISSING] Payment terms conflict between drafts."
    assert notes is not None
    assert any("INV-23 (contract_ambiguities[0].conflicting_clauses): still unresolved after 2 extraction retries." in n for n in notes)
    assert any("INV-99: escalated without retry (not a single-field target)." in n for n in notes)


# ---------------------------------------------------------------------------
# MemorySaver checkpointing: interrupt mid-retry-loop and resume
# ---------------------------------------------------------------------------

def test_memory_saver_interrupt_and_resume_mid_retry_loop():
    baseline = _baseline_with_inv23()
    report = validate_and_repair_baseline(baseline)
    docs = _sample_docs()
    llm = _SequenceLLM(
        [
            # Attempt 1 fails echo check -> stays on finding_index=0
            _FieldPatch(field_path="wrong.path", value="bad"),
            # Attempt 2 succeeds after resuming from checkpoint
            _FieldPatch(
                field_path="contract_ambiguities[0].conflicting_clauses",
                value="Section 4.2 specifies net 30 payment terms.",
            ),
        ]
    )

    serde = JsonPlusSerializer(allowed_msgpack_modules=_allowed_msgpack_modules())
    checkpointer = MemorySaver(serde=serde)
    app = build_resolver_graph(
        checkpointer=checkpointer,
        interrupt_after=["resolver_node"],
    )
    cfg = {
        "configurable": {
            "thread_id": "test-interrupt-resume-1",
            "llm_client": llm,
        }
    }
    initial_state = {
        "current_baseline": copy.deepcopy(baseline),
        "current_report": copy.deepcopy(report),
        "documents": copy.deepcopy(docs),
        "date_conflict_warning": None,
        "max_retries": 2,
        "retryable_findings": _select_retryable_findings(report),
        "finding_index": 0,
        "attempts_by_key": {},
        "auto_clear_notes": [],
        "escalation_notes": None,
    }

    # Run step 1: executes attempt 1, then pauses at interrupt_after=["resolver_node"].
    app.invoke(initial_state, config=cfg)
    mid_state = app.get_state(cfg)
    assert mid_state.next == ("resolver_node",)
    assert mid_state.values["finding_index"] == 0
    assert list(mid_state.values["attempts_by_key"].values()) == [1]
    assert mid_state.values["current_baseline"].contract_ambiguities[0].conflicting_clauses == (
        "[CITATION MISSING] Payment terms conflict between drafts."
    )

    # Resume from checkpoint: executes attempt 2, pauses after resolver_node with next=("finalize",).
    app.invoke(None, config=cfg)
    after_step2 = app.get_state(cfg)
    assert after_step2.next == ("finalize",)
    assert after_step2.values["finding_index"] == 1
    assert list(after_step2.values["attempts_by_key"].values()) == [2]
    assert after_step2.values["current_baseline"].contract_ambiguities[0].conflicting_clauses == (
        "Section 4.2 specifies net 30 payment terms."
    )

    # Resume once more to run finalize -> END.
    final_state = app.invoke(None, config=cfg)
    end_state = app.get_state(cfg)
    assert end_state.next == ()
    assert final_state["escalation_notes"] is None
    assert not any(
        f.invariant_id == "INV-23" and f.severity in ("error", "warning")
        for f in final_state["current_report"].findings
    )

    # Compare against non-interrupted reference run.
    ref_base, ref_report, ref_notes = _reference_resolve_extraction_findings(
        baseline=copy.deepcopy(baseline),
        validation_report=copy.deepcopy(report),
        documents=copy.deepcopy(docs),
        llm_client=_SequenceLLM(
            [
                _FieldPatch(field_path="wrong.path", value="bad"),
                _FieldPatch(
                    field_path="contract_ambiguities[0].conflicting_clauses",
                    value="Section 4.2 specifies net 30 payment terms.",
                ),
            ]
        ),
        max_retries=2,
    )
    assert final_state["current_baseline"].model_dump_json() == ref_base.model_dump_json()
    assert final_state["current_report"].model_dump_json() == ref_report.model_dump_json()
    assert final_state["escalation_notes"] == ref_notes


# ---------------------------------------------------------------------------
# RES-13: source_corpus sentinel exclusion & invariant-specific escalation labels
# ---------------------------------------------------------------------------

def test_res13_source_corpus_excluded_from_retry_and_skips_attribute_error(caplog):
    corpus_finding = ValidationFinding(
        invariant_id="BAS-12",
        severity="warning",
        field_path="source_corpus",
        message="[corpus_incomplete] Source corpus appears truncated.",
    )
    real_finding = ValidationFinding(
        invariant_id="INV-18",
        severity="warning",
        field_path="sow_awarded_date",
        message="Missing award date.",
    )
    report = ValidationReport(findings=[corpus_finding, real_finding])

    retryable = _select_retryable_findings(report)
    assert [f.field_path for f in retryable] == ["sow_awarded_date"]

    # End-to-end: only the sentinel finding present -> 0 LLM calls, no AttributeError log,
    # escalated immediately without retry.
    corpus_only_report = ValidationReport(findings=[corpus_finding])
    llm = _SequenceLLM([])
    baseline = _baseline_with_inv23()

    with caplog.at_level("WARNING", logger="src.agentic.resolver"):
        resolved, _, notes = resolve_extraction_findings(
            baseline=baseline,
            validation_report=corpus_only_report,
            documents=_sample_docs(),
            llm_client=llm,
            max_retries=2,
        )

    assert llm.prompts == []
    assert resolved == baseline
    assert not any("could not read field_path" in rec.message for rec in caplog.records)
    assert not any("AttributeError" in rec.message for rec in caplog.records)
    assert notes == [
        "BAS-12 (source_corpus): escalated without retry (not a single-field target). "
        "[corpus_incomplete] Source corpus appears truncated."
    ]


def test_res13_format_escalation_notes_invariant_specific_labels():
    findings = [
        ValidationFinding(
            invariant_id="INV-01",
            severity="warning",
            field_path=None,
            message="Gate count mismatch.",
        ),
        ValidationFinding(
            invariant_id="INV-38",
            severity="warning",
            field_path=None,
            message="Conflicting award dates across documents.",
        ),
        ValidationFinding(
            invariant_id="INV-39",
            severity="warning",
            field_path=None,
            message="Deliverable count (20) does not match SOW Work Output item count (4).",
        ),
        ValidationFinding(
            invariant_id="INV-99",
            severity="warning",
            field_path=None,
            message="Future cross-field check.",
        ),
    ]

    notes = _format_escalation_notes(findings, attempts_by_key={})

    assert notes == [
        "INV-01: escalated without retry (human decision required). Gate count mismatch.",
        "INV-38: escalated without retry (human decision required). Conflicting award dates across documents.",
        "INV-39: escalated without retry (granularity/re-extraction check). Deliverable count (20) does not match SOW Work Output item count (4).",
        "INV-99: escalated without retry (not a single-field target). Future cross-field check.",
    ]
