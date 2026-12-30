"""End-to-end UI test for Scope Baseline self-critique escalation in Fact Review."""

from datetime import date

from src.core.models import (
    ProjectStartupCharter,
    Stakeholder,
    StartupKitBaseline,
)
from src.generators.scope_baseline.models import (
    PracticalDecisionExample,
    ScopeBaselineCritiqueError,
    ScopeBaselineCritiqueFinding,
    ScopeBaselineTable5Extraction,
)
from src.orchestrator import StartupKitController
from src.review_storage.local import LocalReviewStorage
from src.review_ui import facts as review_facts


class _AlwaysBadTable5LLMClient:
    """Fake LLM client whose Table 5 responses always fail self-critique (HTL-114 & placeholder)."""

    def __init__(self):
        self.calls: list[str] = []

    def generate_structured(self, prompt: str, schema, system_prompt: str = "", **kwargs):
        self.calls.append(prompt)
        if schema is ScopeBaselineTable5Extraction:
            return ScopeBaselineTable5Extraction(
                examples=[
                    PracticalDecisionExample(
                        classification="Clarification",
                        scenario_description="TBD placeholder scenario for schema wording.",
                        analysis="Minor ambiguity within authorized work.",
                        resolution_and_governance="Approved by Delivery Manager with no change request.",
                    ),
                    PracticalDecisionExample(
                        classification="Reprioritization",
                        scenario_description="Client swaps two backlog stories inside sprint.",
                        analysis="Capacity stays flat.",
                        resolution_and_governance="Talent PM leads reprioritization with Client PO.",
                    ),
                    PracticalDecisionExample(
                        classification="Expansion",
                        scenario_description="Client requests a brand-new external reporting module.",
                        analysis="Adds net-new scope outside baseline.",
                        resolution_and_governance="Talent PM triggers formal change request to Delivery Manager (DM) and PMO Lead.",
                    ),
                    PracticalDecisionExample(
                        classification="Dependency Impact",
                        scenario_description="Client API credentials delayed by 10 business days.",
                        analysis="Blocks integration testing.",
                        resolution_and_governance="Talent PM triggers escalation to Delivery Manager (DM) and PMO Lead.",
                    ),
                ]
            )
        raise AssertionError(f"Unexpected schema requested: {schema}")


def test_fact_review_surfaces_readable_escalation_notes_after_retry_exhaustion(tmp_path, monkeypatch):
    """Clicking 'Generate documents' in Fact Review when Table 5 exhausts retries must:
    1. Run the real retry loop (1 initial + 2 retries = 3 calls with feedback appended).
    2. Catch ScopeBaselineCritiqueError cleanly (zero unhandled exceptions / no traceback).
    3. Render a readable blocking error with escalation notes and retry count in Fact Review.
    4. Leave the run in 'approved' state (not 'generated').
    """
    from tests.test_streamlit_app import _make_app_test

    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    monkeypatch.setattr("src.review_storage.get_review_storage", lambda: storage)

    bad_llm = _AlwaysBadTable5LLMClient()
    real_generate = review_facts.generate_approved_run

    def _generate_with_bad_llm(run_id, storage=None, controller=None, **kwargs):
        if controller is None:
            controller = StartupKitController(llm_client=bad_llm)
        return real_generate(run_id, storage=storage, controller=controller, **kwargs)

    monkeypatch.setattr(review_facts, "generate_approved_run", _generate_with_bad_llm)

    baseline = StartupKitBaseline(
        project_name="Escalation UI Test Project",
        contract_type="Fixed Bid",
        governance_tier="Elevated",
        sow_awarded_date=date(2026, 12, 1),
        award_date_source="stated",
        charter=ProjectStartupCharter(
            project_name="Escalation UI Test Project",
            client_name="Escalation Corp",
            governance_tier="Elevated",
            contract_type="Fixed Bid",
            delivery_manager="Jordan Hayes",
        ),
        stakeholders=[
            Stakeholder(name="Jordan Hayes", role="Delivery Manager", organization="Toptal"),
        ],
    )
    run_id = storage.create_run(
        project_name="Escalation UI Test Project",
        baseline=baseline.model_dump(mode="json"),
        validation_report={"findings": []},
        outputs={
            "kit": False,
            "checklist": False,
            "workbook": False,
            "slides": False,
            "client_deck": False,
            "scope_baseline": True,
        },
    )
    storage.update_status(run_id, "approved", if_state="pending_review")

    at = _make_app_test().run()
    at.radio(key="app_page_selector").set_value("Fact Review").run()
    assert not at.exception

    gen_buttons = [b for b in at.button if b.key == "fact_review_generate_button"]
    assert len(gen_buttons) == 1
    gen_buttons[0].click().run()

    # No unhandled crash / stack trace
    assert not at.exception

    # Real retry loop ran and exhausted (1 initial attempt + 2 default retries)
    assert len(bad_llm.calls) == 3
    assert "Regenerate all 4 examples so every critique finding above is completely resolved." in bad_llm.calls[1]
    assert "Regenerate all 4 examples so every critique finding above is completely resolved." in bad_llm.calls[2]

    # Readable escalation message rendered on Fact Review page
    error_messages = [e.value for e in at.error]
    assert error_messages, "Expected a blocking error message in Fact Review"
    combined = "\n".join(error_messages)
    assert "Scope Baseline generation blocked by self-critique after 2 Table 5 retries:" in combined
    assert "HTL-114 (table5)" in combined
    assert "PLACEHOLDER (table5)" in combined
    assert "Action required:" in combined
    assert "Traceback" not in combined
    assert "ScopeBaselineCritiqueError" not in combined

    # Run stays approved (fail-closed)
    assert storage.get_run(run_id).state == "approved"


def test_format_scope_baseline_critique_error_deterministic_and_singular_retry():
    det_exc = ScopeBaselineCritiqueError(
        findings=[
            ScopeBaselineCritiqueFinding(
                check_id="BAS-01",
                target="table1",
                retryable=False,
                message="Approved deliverable 'D1' is missing from Table 1.",
            )
        ],
        attempts=0,
    )
    det_msg = review_facts.format_scope_baseline_critique_error(det_exc)
    assert "Scope Baseline generation blocked by self-critique:" in det_msg
    assert "Table 5" in det_msg  # action guidance line
    assert "after 0" not in det_msg
    assert "BAS-01 (table1):" in det_msg

    single_retry_exc = ScopeBaselineCritiqueError(
        findings=[
            ScopeBaselineCritiqueFinding(
                check_id="HTL-114",
                target="table5",
                retryable=True,
                message="Clarification lead mismatch.",
            )
        ],
        attempts=1,
    )
    single_msg = review_facts.format_scope_baseline_critique_error(single_retry_exc)
    assert "after 1 Table 5 retry:" in single_msg
    assert "HTL-114 (table5):" in single_msg
