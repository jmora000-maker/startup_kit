"""BUG-01 and BUG-02 regression tests.

- BUG-01: Clamp inverted planned_start (> external_date) to external_date inside
  delivery_sort_key in src/generators/pmo_workbook/builder.py.
- BUG-02: Verify generate_approved_run in the Streamlit Fact Review flow makes zero
  live LLM calls when a mock llm_client is injected.
"""

from datetime import date
from pathlib import Path

from src.core.models import (
    Milestone,
    ProjectStartupCharter,
    Stakeholder,
    StartupKitBaseline,
)
from src.generators.pmo_workbook.builder import build_workbook_model
from src.llm.mock_responses import create_mock_llm_client
from src.orchestrator import StartupKitController
from src.review_storage.local import LocalReviewStorage

APP_FILE = str(Path(__file__).resolve().parent.parent / "src" / "review_ui" / "app.py")


def _milestone_ids_in_order(baseline: StartupKitBaseline, today: date) -> list[str]:
    wb = build_workbook_model(baseline, today=today)
    return [row.milestone_id for row in wb.schedule_rows if row.row_type == "Milestone"]


def test_bug_01_inverted_first_milestone_preserves_phase_order():
    """Reproduction case: today after M1 external_date with no stated award date."""
    baseline = StartupKitBaseline(
        project_name="BUG-01 Repro Project",
        sow_awarded_date=date(2026, 10, 19),
        award_date_source=None,
        milestones=[
            Milestone(id="M1", phase_display="Phase 1 - Foundation", external_date=date(2026, 11, 20), description="Gate 1"),
            Milestone(id="M2", phase_display="Phase 2 - Analytics", external_date=date(2026, 12, 18), description="Gate 2"),
            Milestone(id="M3", phase_display="Phase 3 - Hardening", external_date=date(2027, 1, 15), description="Gate 3"),
            Milestone(id="M4", phase_display="Phase 4 - Go-Live", external_date=date(2027, 1, 22), description="Gate 4"),
        ],
    )

    wb = build_workbook_model(baseline, today=date(2026, 12, 29))
    ms_rows = [row for row in wb.schedule_rows if row.row_type == "Milestone"]

    # Confirm the inversion actually occurred in the fixture under today=2026-12-29.
    assert ms_rows[0].milestone_id == "M1"
    assert ms_rows[0].planned_start > ms_rows[0].external_date
    assert [row.milestone_id for row in ms_rows] == ["M1", "M2", "M3", "M4"]


def test_bug_01_non_inverted_milestones_remain_unchanged():
    """Normal case: when planned_start <= external_date for every milestone, order is unchanged."""
    baseline = StartupKitBaseline(
        project_name="BUG-01 Normal Project",
        sow_awarded_date=date(2026, 10, 19),
        award_date_source="stated",
        milestones=[
            Milestone(id="M1", phase_display="Phase 1 - Foundation", external_date=date(2026, 11, 20), description="Gate 1"),
            Milestone(id="M2", phase_display="Phase 2 - Analytics", external_date=date(2026, 12, 18), description="Gate 2"),
            Milestone(id="M3", phase_display="Phase 3 - Hardening", external_date=date(2027, 1, 15), description="Gate 3"),
            Milestone(id="M4", phase_display="Phase 4 - Go-Live", external_date=date(2027, 1, 22), description="Gate 4"),
        ],
    )

    wb = build_workbook_model(baseline, today=date(2026, 10, 19))
    ms_rows = [row for row in wb.schedule_rows if row.row_type == "Milestone"]

    assert all(row.planned_start <= row.external_date for row in ms_rows)
    assert [row.milestone_id for row in ms_rows] == ["M1", "M2", "M3", "M4"]


def test_bug_01_two_simultaneously_inverted_milestones_sort_by_external_date():
    """When M1 and M2 both have planned_start > external_date, both clamp to external_date."""
    baseline = StartupKitBaseline(
        project_name="BUG-01 Double Inversion",
        sow_awarded_date=date(2026, 10, 19),
        award_date_source=None,
        milestones=[
            Milestone(id="M1", phase_display="Phase 1 - Discovery", external_date=date(2026, 11, 20), description="Gate 1"),
            Milestone(id="M2", phase_display="Phase 2 - Design", external_date=date(2026, 11, 22), description="Gate 2"),
            Milestone(id="M3", phase_display="Phase 3 - Build", external_date=date(2027, 1, 15), description="Gate 3"),
            Milestone(id="M4", phase_display="Phase 4 - Launch", external_date=date(2027, 1, 22), description="Gate 4"),
        ],
    )

    wb = build_workbook_model(baseline, today=date(2026, 12, 29))
    ms_rows = [row for row in wb.schedule_rows if row.row_type == "Milestone"]

    inverted = [row.milestone_id for row in ms_rows if row.planned_start > row.external_date]
    assert inverted == ["M1", "M2"]
    assert [row.milestone_id for row in ms_rows] == ["M1", "M2", "M3", "M4"]


def test_bug_02_generate_approved_run_in_app_test_makes_zero_live_llm_calls(tmp_path, monkeypatch):
    """Clicking Generate documents in Fact Review must not construct a live LLM client."""
    from src.review_ui import facts as review_facts
    from tests.test_streamlit_app import _make_app_test

    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    monkeypatch.setattr("src.review_storage.get_review_storage", lambda: storage)

    def _forbid_live_llm_client(*args, **kwargs):
        raise AssertionError("Live LLM client construction is forbidden in this test")

    monkeypatch.setattr("src.orchestrator.build_llm_client", _forbid_live_llm_client)

    real_generate = review_facts.generate_approved_run
    mock_llm = create_mock_llm_client()
    injected_controllers = []

    def _generate_with_mock_llm(run_id, storage=None, controller=None, **kwargs):
        if controller is None:
            controller = StartupKitController(llm_client=mock_llm)
        injected_controllers.append(controller)
        return real_generate(run_id, storage=storage, controller=controller, **kwargs)

    monkeypatch.setattr(review_facts, "generate_approved_run", _generate_with_mock_llm)

    baseline = StartupKitBaseline(
        project_name="No Live LLM Project",
        contract_type="Fixed Bid",
        governance_tier="Elevated",
        sow_awarded_date=date(2026, 12, 1),
        award_date_source="stated",
        charter=ProjectStartupCharter(
            project_name="No Live LLM Project",
            client_name="No Live Corp",
            governance_tier="Elevated",
            contract_type="Fixed Bid",
            delivery_manager="Jordan Hayes",
        ),
        stakeholders=[
            Stakeholder(name="Jordan Hayes", role="Delivery Manager", organization="Toptal"),
        ],
    )
    run_id = storage.create_run(
        project_name="No Live LLM Project",
        baseline=baseline.model_dump(mode="json"),
        validation_report={"findings": []},
    )
    storage.update_status(run_id, "approved", if_state="pending_review")

    at = _make_app_test().run()
    at.radio(key="app_page_selector").set_value("Fact Review").run()
    assert not at.exception

    gen_buttons = [b for b in at.button if b.key == "fact_review_generate_button"]
    assert len(gen_buttons) == 1
    gen_buttons[0].click().run()
    assert not at.exception
    assert len(injected_controllers) == 1
    assert injected_controllers[0].llm_client is mock_llm
    assert storage.get_run(run_id).state == "generated"
    assert len(at.download_button) >= 4
