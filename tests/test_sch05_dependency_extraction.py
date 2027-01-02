"""Unit tests for SCH-05: LLM-augmented Schedule dependency extraction with regex fallback."""

import json
import re
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.core.models import (
    DependencyAssumptionItem,
    Milestone,
    StartupKitBaseline,
)
from src.core.outputs import OutputSelection
from src.generators.pmo_workbook import builder as wb_builder
from src.generators.pmo_workbook.builder import build_workbook_model
from src.generators.pmo_workbook.dependency_extraction import (
    MilestoneDependencyLink,
    ScheduleDependencyExtraction,
    validate_schedule_dependencies,
)
from src.generators.pmo_workbook.task_planning import DeliverableTaskPlan, PlannedTask
from src.orchestrator import StartupKitController
from src.review_ui.facts import build_fact_categories

CACHE_FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "llm_cache"
    / "58886d8622512dbb3b931707ca11dca6fc683c4a77d1e8f1655d07aaaa74a0c4.json"
)
START = date(2026, 3, 2)


def _load_executes_sequentially_baseline() -> StartupKitBaseline:
    """Load the real cached MilestonesExtraction fixture containing 'executes sequentially'."""
    data = json.loads(CACHE_FIXTURE.read_text(encoding="utf-8"))
    milestones = [Milestone.model_validate(m) for m in data["response"]["milestones"]]
    return StartupKitBaseline(
        project_name="Cached Sequential Fixture",
        contract_type="Fixed Bid",
        milestones=milestones,
    )


def _ms_rows(wb):
    return {r.milestone_id: r for r in wb.schedule_rows if r.row_type == "Milestone"}


def _make_mock_task_plan(prompt: str) -> DeliverableTaskPlan:
    id_match = re.search(r"^- ID:\s*(.+)$", prompt, re.MULTILINE)
    name_match = re.search(r"^- Name:\s*(.+)$", prompt, re.MULTILINE)
    days_match = re.search(r"\((\d+)\s+working days available", prompt)
    deliv_id = id_match.group(1).strip() if id_match else "DEL-01"
    deliv_name = name_match.group(1).strip() if name_match else deliv_id
    avail = max(1, int(days_match.group(1))) if days_match else 5
    d1 = max(0.5, round(avail * 0.25, 1))
    d2 = max(0.5, round(avail * 0.45, 1))
    d3 = max(0.25, round(max(0.25, avail - d1 - d2), 1))
    if d1 + d2 + d3 > avail:
        each = round(avail / 3.0, 2)
        d1, d2, d3 = each, each, round(avail - 2 * each, 2)
    return DeliverableTaskPlan(
        deliverable_id=deliv_id,
        tasks=[
            PlannedTask(
                task_id="T1",
                name=f"Confirm scope and requirements for {deliv_name}",
                owner_role="Talent PM",
                depends_on=[],
                duration_p50_days=d1,
                duration_p80_days=round(d1 * 1.2, 2),
                rationale="Align inputs and acceptance expectations.",
            ),
            PlannedTask(
                task_id="T2",
                name=f"Execute core work for {deliv_name}",
                owner_role="Delivery Manager",
                depends_on=["T1"],
                duration_p50_days=d2,
                duration_p80_days=round(d2 * 1.25, 2),
                rationale="Primary deliverable execution.",
            ),
            PlannedTask(
                task_id="T3",
                name=f"Review and finalize {deliv_name}",
                owner_role="Delivery Manager",
                depends_on=["T2"],
                duration_p50_days=d3,
                duration_p80_days=round(d3 * 1.2, 2),
                rationale="Verify quality and prepare handoff.",
            ),
        ],
    )


def _schema_calls(llm, schema):
    return [
        c for c in llm.generate_structured.call_args_list
        if (len(c.args) >= 2 and c.args[1] is schema) or c.kwargs.get("schema") is schema
    ]


def _stub_llm(return_value=None, side_effect=None):
    client = MagicMock()

    def _dispatch(prompt, schema=None, *args, **kwargs):
        if schema is DeliverableTaskPlan:
            return _make_mock_task_plan(prompt)
        if side_effect is not None:
            if isinstance(side_effect, BaseException):
                raise side_effect
            return side_effect(prompt, schema, *args, **kwargs)
        return return_value

    client.last_provider_used = "mock"
    client.last_provider_matches_default = True
    client.last_provider_info = {"provider": "mock", "selection": "mock", "matches_default": True}
    client.generate_structured.side_effect = _dispatch
    return client


def test_cached_executes_sequentially_fixture_before_and_after():
    """Failure mode #3: regex misses 'executes sequentially'; LLM extraction recovers M2<-M1, M3<-M2."""
    baseline = _load_executes_sequentially_baseline()
    exact_text = "Work executes sequentially across the three delivery phases."

    # Before (regex only, llm_client=None): all predecessors empty
    wb_regex = build_workbook_model(baseline, start_date=START, llm_client=None)
    rows_regex = _ms_rows(wb_regex)
    assert rows_regex["M1"].predecessor == ""
    assert rows_regex["M2"].predecessor == ""
    assert rows_regex["M3"].predecessor == ""

    # After (LLM extraction grounded verbatim in the fixture text)
    extraction = ScheduleDependencyExtraction(
        links=[
            MilestoneDependencyLink(
                milestone_id="M2",
                predecessor_milestone_id="M1",
                link_type="sequential_gate_assumption",
                source_text=exact_text,
                source_item_id=None,
            ),
            MilestoneDependencyLink(
                milestone_id="M3",
                predecessor_milestone_id="M2",
                link_type="sequential_gate_assumption",
                source_text=exact_text,
                source_item_id=None,
            ),
        ]
    )
    llm = _stub_llm(return_value=extraction)
    wb_llm = build_workbook_model(baseline, start_date=START, llm_client=llm)
    rows_llm = _ms_rows(wb_llm)

    assert llm.generate_structured.call_count == 1
    assert rows_llm["M1"].predecessor == ""
    assert rows_llm["M2"].predecessor == "M1"
    assert rows_llm["M3"].predecessor == "M2"
    assert "Predecessor from sequential-gate assumption (SOW)" in rows_llm["M2"].notes
    assert "Predecessor from sequential-gate assumption (SOW)" in rows_llm["M3"].notes

    # Deterministic date arithmetic stays identical
    for mid in ("M1", "M2", "M3"):
        assert rows_llm[mid].planned_start == rows_regex[mid].planned_start
        assert rows_llm[mid].planned_finish == rows_regex[mid].planned_finish
        assert rows_llm[mid].date_basis == rows_regex[mid].date_basis


def test_validator_rejects_self_forward_unknown_and_cycle():
    """Failure mode #1: validator rejects self-referencing, forward, unknown, and cyclic links."""
    valid_ids = {"M1", "M2", "M3"}
    order = {"M1": 0, "M2": 1, "M3": 2}
    sources = ["M1 before M2", "M2 before M3", "M3 before M1"]

    # Self-link
    findings = validate_schedule_dependencies(
        [
            MilestoneDependencyLink(
                milestone_id="M1",
                predecessor_milestone_id="M1",
                link_type="milestone_acceptance_gate",
                source_text="M1 before M2",
            )
        ],
        valid_milestone_ids=valid_ids,
        ms_order_index=order,
        allowed_source_texts=sources,
    )
    assert any("self-referencing" in f for f in findings)

    # Forward link
    findings = validate_schedule_dependencies(
        [
            MilestoneDependencyLink(
                milestone_id="M1",
                predecessor_milestone_id="M2",
                link_type="milestone_acceptance_gate",
                source_text="M1 before M2",
            )
        ],
        valid_milestone_ids=valid_ids,
        ms_order_index=order,
        allowed_source_texts=sources,
    )
    assert any("forward" in f for f in findings)

    # Unknown milestone ID
    findings = validate_schedule_dependencies(
        [
            MilestoneDependencyLink(
                milestone_id="M2",
                predecessor_milestone_id="M99",
                link_type="milestone_acceptance_gate",
                source_text="M1 before M2",
            )
        ],
        valid_milestone_ids=valid_ids,
        ms_order_index=order,
        allowed_source_texts=sources,
    )
    assert any("unknown predecessor_milestone_id" in f for f in findings)

    # Cycle (checked when order index is not supplied)
    findings = validate_schedule_dependencies(
        [
            MilestoneDependencyLink(
                milestone_id="M1",
                predecessor_milestone_id="M2",
                link_type="milestone_acceptance_gate",
                source_text="M1 before M2",
            ),
            MilestoneDependencyLink(
                milestone_id="M2",
                predecessor_milestone_id="M1",
                link_type="milestone_acceptance_gate",
                source_text="M2 before M3",
            ),
        ],
        valid_milestone_ids=valid_ids,
        ms_order_index=None,
        allowed_source_texts=sources,
    )
    assert any("cycle" in f for f in findings)


def test_validator_rejects_fabricated_and_empty_source_text():
    """Anti-hallucination grounding check: fabricated or empty source_text is rejected."""
    valid_ids = {"M1", "M2"}
    order = {"M1": 0, "M2": 1}
    sources = ["Client provides API credentials before week 5."]

    fabricated = validate_schedule_dependencies(
        [
            MilestoneDependencyLink(
                milestone_id="M2",
                predecessor_milestone_id="M1",
                link_type="milestone_acceptance_gate",
                source_text="Phase 1 must be signed off before Phase 2 starts.",
            )
        ],
        valid_milestone_ids=valid_ids,
        ms_order_index=order,
        allowed_source_texts=sources,
    )
    assert any("ungrounded source_text" in f for f in fabricated)

    empty = validate_schedule_dependencies(
        [
            MilestoneDependencyLink(
                milestone_id="M2",
                predecessor_milestone_id="M1",
                link_type="milestone_acceptance_gate",
                source_text="   ",
            )
        ],
        valid_milestone_ids=valid_ids,
        ms_order_index=order,
        allowed_source_texts=sources,
    )
    assert any("empty source_text" in f for f in empty)


def test_failure_mode_1_forward_link_rejected_and_falls_back():
    """When LLM proposes a forward link M1<-M2, validation rejects it and regex fallback + DT-06 yield M1=''."""
    baseline = StartupKitBaseline(
        project_name="Forward Link Test",
        contract_type="Fixed Bid",
        milestones=[
            Milestone(
                id="M1",
                description="P1 Foundation accepted: shell (weeks 1-4)",
                key_dependencies=["P2 Services accepted before P1 begins"],
            ),
            Milestone(
                id="M2",
                description="P2 Services accepted: APIs (weeks 5-8)",
                key_dependencies=["P1 Foundation accepted"],
            ),
        ],
    )
    bad_extraction = ScheduleDependencyExtraction(
        links=[
            MilestoneDependencyLink(
                milestone_id="M1",
                predecessor_milestone_id="M2",
                link_type="milestone_acceptance_gate",
                source_text="P2 Services accepted before P1 begins",
            ),
        ]
    )
    llm = _stub_llm(return_value=bad_extraction)
    wb = build_workbook_model(baseline, start_date=START, llm_client=llm)
    rows = _ms_rows(wb)

    assert llm.generate_structured.call_count == 1
    assert rows["M1"].predecessor == ""
    assert rows["M2"].predecessor == "M1"


def test_failure_mode_2_global_sequential_assumption_via_llm(arc_run2):
    """Failure mode #2: M2 omits 'P1 Foundation accepted'; LLM links M2<-M1 via ASM-01 while keeping HS-4781."""
    asm01_text = next(
        d.description for d in arc_run2.dependencies_assumptions if d.id == "ASM-01"
    )
    extraction = ScheduleDependencyExtraction(
        links=[
            MilestoneDependencyLink(
                milestone_id="M2",
                predecessor_milestone_id="M1",
                link_type="sequential_gate_assumption",
                source_text=asm01_text,
                source_item_id="ASM-01",
            ),
            MilestoneDependencyLink(
                milestone_id="M3",
                predecessor_milestone_id="M2",
                link_type="sequential_gate_assumption",
                source_text=asm01_text,
                source_item_id="ASM-01",
            ),
            MilestoneDependencyLink(
                milestone_id="M4",
                predecessor_milestone_id="M3",
                link_type="sequential_gate_assumption",
                source_text=asm01_text,
                source_item_id="ASM-01",
            ),
        ]
    )
    llm = _stub_llm(return_value=extraction)
    wb = build_workbook_model(arc_run2, start_date=START, llm_client=llm)
    rows = _ms_rows(wb)

    assert rows["M1"].predecessor == ""
    assert rows["M2"].predecessor == "M1"
    assert rows["M3"].predecessor == "M2"
    assert rows["M4"].predecessor == "M3"
    assert "Predecessor from sequential-gate assumption (ASM-01)" in rows["M2"].notes
    assert "HS-4781" in rows["M2"].client_prerequisites


def test_fallback_on_llm_exception_matches_regex(arc_baseline):
    """Simulated LLM exception cleanly falls back to existing deterministic regex extraction."""
    wb_regex = build_workbook_model(arc_baseline, start_date=START, llm_client=None)
    llm = _stub_llm(side_effect=RuntimeError("simulated API outage"))
    wb_fallback = build_workbook_model(arc_baseline, start_date=START, llm_client=llm)

    assert len(_schema_calls(llm, ScheduleDependencyExtraction)) == 1
    r_regex = _ms_rows(wb_regex)
    r_fb = _ms_rows(wb_fallback)
    assert list(r_regex.keys()) == list(r_fb.keys())
    for mid in r_regex:
        assert r_fb[mid].predecessor == r_regex[mid].predecessor
        assert r_fb[mid].client_prerequisites == r_regex[mid].client_prerequisites
        assert r_fb[mid].planned_start == r_regex[mid].planned_start
        assert r_fb[mid].planned_finish == r_regex[mid].planned_finish


def test_ungrounded_llm_output_falls_back_to_regex(arc_baseline):
    """When LLM returns an ungrounded source_text, validator rejects it and regex fallback runs."""
    bad = ScheduleDependencyExtraction(
        links=[
            MilestoneDependencyLink(
                milestone_id="M2",
                predecessor_milestone_id="M1",
                link_type="milestone_acceptance_gate",
                source_text="Totally fabricated sentence not in baseline.",
            )
        ]
    )
    llm = _stub_llm(return_value=bad)
    wb = build_workbook_model(arc_baseline, start_date=START, llm_client=llm)
    rows = _ms_rows(wb)

    assert len(_schema_calls(llm, ScheduleDependencyExtraction)) == 1
    assert rows["M1"].predecessor == ""
    assert rows["M2"].predecessor == "M1"
    assert rows["M3"].predecessor == "M2"
    assert rows["M4"].predecessor == "M3"


def test_orchestrator_threads_llm_client_to_workbook_model(arc_baseline, tmp_path: Path):
    """generate_from_baseline() passes self.llm_client into export_pmo_workbook / build_workbook_model."""
    llm = _stub_llm(return_value=ScheduleDependencyExtraction(links=[]))
    controller = StartupKitController(llm_client=llm)
    outputs = OutputSelection(
        kit=False,
        checklist=False,
        workbook=True,
        slides=False,
        client_deck=False,
        scope_baseline=False,
    )

    controller.generate_from_baseline(
        baseline=arc_baseline,
        output_dir=tmp_path,
        outputs=outputs,
        start_date=START,
    )
    assert len(_schema_calls(llm, ScheduleDependencyExtraction)) == 1
    assert len(_schema_calls(llm, DeliverableTaskPlan)) >= 1


def test_fact_review_ui_render_passes_no_llm_client(arc_baseline):
    """Fact Review UI render path must keep llm_client=None and trigger zero LLM calls."""
    real_build = wb_builder.build_workbook_model
    seen_llm_clients = []

    def spy_build(*args, **kwargs):
        seen_llm_clients.append(kwargs.get("llm_client"))
        return real_build(*args, **kwargs)

    with patch("src.review_ui.facts.build_workbook_model", side_effect=spy_build):
        build_fact_categories(arc_baseline)

    assert seen_llm_clients == [None]


def test_arc_baseline_llm_matches_regex_oracle_parity(arc_baseline):
    """Regression parity: LLM-extracted acceptance gates match regex-only dates, order, and prereqs."""
    wb_regex = build_workbook_model(arc_baseline, start_date=START, llm_client=None)
    extraction = ScheduleDependencyExtraction(
        links=[
            MilestoneDependencyLink(
                milestone_id="M2",
                predecessor_milestone_id="M1",
                link_type="milestone_acceptance_gate",
                source_text="P1 Foundation accepted",
            ),
            MilestoneDependencyLink(
                milestone_id="M3",
                predecessor_milestone_id="M2",
                link_type="milestone_acceptance_gate",
                source_text="P2a Services and Data accepted",
            ),
            MilestoneDependencyLink(
                milestone_id="M4",
                predecessor_milestone_id="M3",
                link_type="milestone_acceptance_gate",
                source_text="P2b Frontend accepted",
            ),
        ]
    )
    llm = _stub_llm(return_value=extraction)
    wb_llm = build_workbook_model(arc_baseline, start_date=START, llm_client=llm)

    r_regex = [r for r in wb_regex.schedule_rows if r.row_type == "Milestone"]
    r_llm = [r for r in wb_llm.schedule_rows if r.row_type == "Milestone"]
    assert [r.milestone_id for r in r_llm] == [r.milestone_id for r in r_regex]
    for a, b in zip(r_llm, r_regex):
        assert a.predecessor == b.predecessor
        assert a.planned_start == b.planned_start
        assert a.planned_finish == b.planned_finish
        assert a.date_basis == b.date_basis
        assert a.client_prerequisites == b.client_prerequisites
