"""Tests for Part A (cross-deck condensation reuse) and Part B (DCK-03 self-critique/retry loop)."""

from datetime import date
from pathlib import Path
from typing import List, Optional
from unittest.mock import patch

from src.config import AppConfig, config
from src.core.outputs import OutputSelection
from src.generators.client_deck.fit import (
    DeckCondensationFinding,
    _fallback_condense_sentences,
    _fallback_condense_solution_overview,
    condense_problem_statement,
    condense_solution_overview,
    condense_why_are_we_doing_this,
    critique_condensed_text,
)
from src.generators.governance_deck.builder import build_governance_deck_model
from src.generators.pmo_workbook.builder import build_workbook_model
from src.orchestrator import StartupKitController
from tests.deck_bundle import load_baseline


class _SequencedLLMClient:
    """Mock LLM client returning a predetermined sequence of text responses and recording prompts."""

    def __init__(self, responses: List[str]):
        self._responses = list(responses)
        self.prompts: List[str] = []

    def generate_text(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        self.prompts.append(prompt)
        if not self._responses:
            raise RuntimeError("No more mock responses configured")
        return self._responses.pop(0)


class _DivergentLLMClient:
    """Returns a slightly different valid narrative on every call to prove reuse vs. re-invocation."""

    _LABELS = ("Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta")

    def __init__(self):
        self.calls: List[str] = []

    def generate_text(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        idx = len(self.calls)
        label = self._LABELS[idx % len(self._LABELS)]
        self.calls.append(prompt)
        if "initiative purpose" in prompt.lower():
            return f"{label} plan: Modernize PG&E OCP to eliminate legacy stored procedures and build a cloud baseline."
        if "problem statement" in prompt.lower():
            return f"{label} view: Legacy OCP suffers failures and manual overrides skewing 3-hour compliance checks."
        if "solution overview" in prompt.lower():
            return (
                f"{label} approach: Inventory OCP workloads, map dependencies, and deliver a target cloud architecture "
                "and sequenced roadmap within three weeks."
            )
        return f"{label}: Delivered OCP modernization outcomes."


def _long_purpose_baseline():
    baseline = load_baseline("arc_genomics").model_copy(deep=True)
    baseline.charter.project_purpose = (
        "Modernize PG&E's core Outage Communication Pipeline (OCP) to eliminate legacy stored-procedure architecture, "
        "remediate production instability and compliance data gaps, and establish a decoupled, cloud-native baseline on AWS."
    )
    baseline.charter.problem_statement = (
        "The legacy OCP application suffers recurring production failures with no clear root cause, "
        "and no internal staff understand its codebase, which keeps all logic in stored procedures. "
        "Its semi-manual data integrations and failure to flag manually overridden data points skew averages "
        "and cause missing data at required 3-hour compliance intervals."
    )
    baseline.charter.solution_overview = (
        "The team inventories the OCP application, infrastructure, and data stores, maps their dependencies, "
        "and assigns each workload a 7 Rs disposition backed by documented rationale. It then builds on these "
        "findings to recommend a target architecture, model multi-year costs and TCO against the current state, "
        "and group workloads into sequenced migration waves with a roadmap. All outputs are delivered as a "
        "single Cloud Migration Assessment Report over three weeks, with weekly status reporting to the client sponsor."
    )
    return baseline


def test_app_config_has_max_deck_retries_default():
    assert hasattr(AppConfig, "max_deck_retries") or hasattr(config, "max_deck_retries")
    assert config.max_deck_retries == 2


def test_critique_flags_length_ellipsis_numeric_generic_and_dropped_facts():
    source = (
        "Modernize PG&E OCP platform to resolve 3-hour compliance gaps and eliminate stored-procedure bottlenecks."
    )

    overflow = "PG&E OCP platform modernization. " * 10
    f_len = critique_condensed_text(source, overflow.strip(), field_name="problem_statement", max_chars=180)
    assert any(f.category == "length_overflow" for f in f_len)

    ellipsis = "PG&E OCP modernization removes stored-procedure bottlenecks..."
    f_ell = critique_condensed_text(source, ellipsis, field_name="problem_statement", max_chars=180)
    assert any(f.category == "incomplete_sentence" for f in f_ell)

    bad_num = "Modernize PG&E OCP to fix 99-hour compliance gaps and remove bottlenecks."
    f_num = critique_condensed_text(source, bad_num, field_name="problem_statement", max_chars=180)
    assert any(f.category == "numeric_mismatch" and "99" in f.message for f in f_num)

    generic = "Deliver a best-in-class holistic approach to modernize PG&E OCP."
    f_gen = critique_condensed_text(source, generic, field_name="problem_statement", max_chars=180)
    assert any(f.category == "generic_phrasing" for f in f_gen)

    # Attribution rule: if the source already contains the phrase, condensation must NOT be blamed for it.
    source_with_phrase = "Build a best-in-class PG&E OCP pipeline to resolve 3-hour compliance gaps."
    f_attr = critique_condensed_text(
        source_with_phrase,
        "Build a best-in-class PG&E OCP pipeline for 3-hour compliance.",
        field_name="problem_statement",
        max_chars=180,
    )
    assert not any(f.category == "generic_phrasing" for f in f_attr)

    dropped = "Modernize the legacy application to improve reliability and compliance."
    f_drop = critique_condensed_text(source, dropped, field_name="problem_statement", max_chars=180)
    assert any(f.category == "dropped_fact" for f in f_drop)


def test_condensation_retries_with_feedback_and_succeeds_for_all_three_fields():
    source_why = (
        "Modernize PG&E's core Outage Communication Pipeline (OCP) to eliminate legacy stored-procedure architecture, "
        "remediate production instability and compliance data gaps, and establish a decoupled, cloud-native baseline on AWS."
    )
    client_why = _SequencedLLMClient([
        "Deliver a world-class holistic approach for 99% uptime.",
        "Modernize PG&E OCP to eliminate stored procedures and establish an AWS baseline.",
    ])
    notes_why: List[str] = []
    out_why = condense_why_are_we_doing_this(
        source_why,
        max_chars=180,
        llm_client=client_why,
        max_retries=2,
        escalation_notes=notes_why,
    )
    assert len(client_why.prompts) == 2
    assert "PREVIOUS ATTEMPT 1 FAILED SELF-CRITIQUE" in client_why.prompts[1]
    assert "numeric_mismatch" in client_why.prompts[1]
    assert "generic_phrasing" in client_why.prompts[1]
    assert out_why == "Modernize PG&E OCP to eliminate stored procedures and establish an AWS baseline."
    assert notes_why == []

    source_prob = (
        "The legacy OCP application suffers recurring production failures with no clear root cause, "
        "and no internal staff understand its codebase, which keeps all logic in stored procedures. "
        "Its semi-manual data integrations skew averages at required 3-hour compliance intervals."
    )
    client_prob = _SequencedLLMClient([
        "Legacy OCP suffers failures and needs modernization...",
        "Legacy OCP suffers recurring failures and unflagged overrides skewing 3-hour compliance.",
    ])
    out_prob = condense_problem_statement(source_prob, max_chars=180, llm_client=client_prob, max_retries=2)
    assert len(client_prob.prompts) == 2
    assert "ellipsis" in client_prob.prompts[1]
    assert out_prob == "Legacy OCP suffers recurring failures and unflagged overrides skewing 3-hour compliance."

    source_sol = (
        "The team inventories the OCP application, infrastructure, and data stores, maps their dependencies, "
        "and assigns each workload a 7 Rs disposition backed by documented rationale. It then recommends a target "
        "architecture and multi-year TCO model with sequenced migration waves and a full roadmap delivered as a "
        "single Cloud Migration Assessment Report over 3 weeks."
    )
    client_sol = _SequencedLLMClient([
        "A" * 320 + ".",
        "Inventory OCP workloads with 7 Rs dispositions, recommend target architecture and TCO model, and deliver a roadmap in 3 weeks.",
    ])
    out_sol = condense_solution_overview(source_sol, max_chars=300, llm_client=client_sol, max_retries=2)
    assert len(client_sol.prompts) == 2
    assert "length_overflow" in client_sol.prompts[1]
    assert len(out_sol) <= 300


def test_condensation_exhaustion_falls_back_deterministically_and_records_escalation_notes():
    source = (
        "Modernize PG&E's core Outage Communication Pipeline (OCP) to eliminate legacy stored-procedure architecture, "
        "remediate production instability and compliance data gaps, and establish a decoupled, cloud-native baseline on AWS."
    )
    bad_llm = _SequencedLLMClient([
        "Deliver a best-in-class 42-day modernization.",
        "Deliver a world-class 42-day modernization.",
        "Deliver a cutting-edge 42-day modernization.",
    ])
    notes: List[str] = []
    findings: List[DeckCondensationFinding] = []
    out = condense_why_are_we_doing_this(
        source,
        max_chars=180,
        llm_client=bad_llm,
        max_retries=2,
        escalation_notes=notes,
        findings_out=findings,
    )

    assert len(bad_llm.prompts) == 3  # 1 initial + 2 retries
    assert out == _fallback_condense_sentences(source, 180)
    assert "42" not in out
    assert len(notes) == 1
    assert "exhausted 2 retries" in notes[0]
    assert "why_are_we_doing_this" in notes[0]
    assert any(f.category == "numeric_mismatch" for f in findings)

    # Also confirm solution overview exhaustion uses its own fallback helper.
    sol_source = (
        "The team inventories OCP workloads and maps dependencies. "
        "It then models multi-year TCO and migration waves. "
        "All outputs are delivered as a single Cloud Migration Assessment Report over three weeks."
    )
    bad_sol_llm = _SequencedLLMClient(["Cutting-edge 99-week plan.", "Best-in-class 99-week plan."])
    sol_notes: List[str] = []
    sol_out = condense_solution_overview(
        sol_source,
        max_chars=120,
        llm_client=bad_sol_llm,
        max_retries=1,
        escalation_notes=sol_notes,
    )
    assert sol_out == _fallback_condense_solution_overview(sol_source, 120)
    assert len(sol_notes) == 1
    assert "solution_overview" in sol_notes[0]


def test_combined_run_reuses_client_slide5_and_slide6_in_governance_deck(tmp_path: Path):
    baseline = _long_purpose_baseline()
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    llm = _DivergentLLMClient()

    controller = StartupKitController(llm_client=llm)
    outputs = OutputSelection(
        kit=False,
        checklist=False,
        workbook=False,
        slides=True,
        client_deck=True,
        scope_baseline=False,
    )

    result = controller.generate_from_baseline(
        baseline=baseline,
        output_dir=tmp_path / "combined",
        outputs=outputs,
        wb_model=wb,
    )

    assert len(llm.calls) == 3, f"Expected 3 shared LLM calls, got {len(llm.calls)}"
    assert result.client_deck is not None and result.client_deck.model is not None
    assert result.governance_deck is not None and result.governance_deck.model is not None

    c5 = result.client_deck.model.slide5
    g13 = result.governance_deck.model.slide13
    assert g13.why_are_we_doing_this == c5.why_are_we_doing_this
    assert g13.what_problem_are_we_solving == c5.what_problem_are_we_solving
    assert g13.what_does_success_look_like == c5.what_does_success_look_like

    c6 = result.client_deck.model.slide6
    g14 = result.governance_deck.model.slide14
    assert g14.solution_overview == c6.solution_overview
    assert g14.out_of_scope == c6.out_of_scope


def test_governance_only_run_still_invokes_condensation_independently():
    baseline = _long_purpose_baseline()
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    llm = _DivergentLLMClient()

    gov_model = build_governance_deck_model(baseline, wb=wb, llm_client=llm)

    assert len(llm.calls) == 3
    assert gov_model.slide13.why_are_we_doing_this.startswith("Alpha plan:")
    assert gov_model.slide13.what_problem_are_we_solving.startswith("Beta view:")
    assert gov_model.slide14.solution_overview.startswith("Gamma approach:")


def test_combined_run_surfaces_condensation_fallback_notes_on_deck_artifact(tmp_path: Path):
    baseline = _long_purpose_baseline()
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    llm = _SequencedLLMClient(
        ["World-class 99% plan."] * 10
    )

    controller = StartupKitController(llm_client=llm)
    outputs = OutputSelection(
        kit=False,
        checklist=False,
        workbook=False,
        slides=True,
        client_deck=True,
        scope_baseline=False,
    )

    result = controller.generate_from_baseline(
        baseline=baseline,
        output_dir=tmp_path / "fallback_surface",
        outputs=outputs,
        wb_model=wb,
    )

    deck_state = result.artifacts["deck"]
    assert deck_state.status == "complete"
    assert deck_state.risk_flag == "condensation_fallback"
    assert any("DCK-03 condensation" in n for n in deck_state.notes)
    # Because Governance reuses Client's slide 5/6, Client's fallback text matches Governance verbatim.
    assert result.governance_deck.model.slide13.why_are_we_doing_this == result.client_deck.model.slide5.why_are_we_doing_this


def test_combined_run_isolates_client_failure_so_governance_still_runs(tmp_path: Path):
    baseline = _long_purpose_baseline()
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    llm = _DivergentLLMClient()

    controller = StartupKitController(llm_client=llm)
    outputs = OutputSelection(
        kit=False,
        checklist=False,
        workbook=False,
        slides=True,
        client_deck=True,
        scope_baseline=False,
    )

    with patch("src.orchestrator.export_client_deck", side_effect=RuntimeError("boom")):
        result = controller.generate_from_baseline(
            baseline=baseline,
            output_dir=tmp_path / "client_boom",
            outputs=outputs,
            wb_model=wb,
        )

    assert result.client_deck is None
    assert result.governance_deck is not None
    assert len(llm.calls) == 3
    assert result.artifacts["deck"].status == "complete"
    assert result.artifacts["deck"].risk_flag == "partial_failure"
