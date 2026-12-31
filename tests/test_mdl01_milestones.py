"""MDL-01: Tests for milestone fabrication prevention, zero-milestone end-date binding,
aggregator buffer-floor warning, and builder inversion guard.
"""

import logging
from datetime import date
from unittest.mock import MagicMock

import pytest

from src.core.models import (
    AWARD_DATE_SOURCE_STATED,
    CharterExtraction,
    Deliverable,
    DeliverablesExtraction,
    ExtractedDocument,
    Milestone,
    MilestonesExtraction,
    ProjectStartupCharter,
    RAIDExtraction,
    StartupKitBaseline,
)
from src.extractors.date_extractor import extract_stated_award_date, extract_stated_end_date
from src.generators.pmo_workbook.builder import build_workbook_model
from src.generators.pmo_workbook.mapping import map_deliverables_to_milestones_v2
from src.generators.pmo_workbook.task_planning import (
    DeliverableTaskPlan,
    PlannedTask,
)
from src.llm.aggregator import BaselineAggregator
from src.llm.parsers import MilestonesDomainExtractor
from src.llm.prompts import MILESTONES_PROMPT


def test_milestones_prompt_forbids_fabricating_from_start_completion_dates():
    assert "OPTIONAL" in MILESTONES_PROMPT
    assert "Estimated Start Date" in MILESTONES_PROMPT
    assert "Estimated Completion Date" in MILESTONES_PROMPT
    assert "empty list" in MILESTONES_PROMPT
    assert '"milestones": []' in MILESTONES_PROMPT
    assert "NOT a milestone" in MILESTONES_PROMPT
    assert "IS a milestone" in MILESTONES_PROMPT


def test_extract_stated_end_date_parses_completion_date():
    doc = ExtractedDocument(
        file_name="sow.pdf",
        file_path="sow.pdf",
        file_type="pdf",
        metadata={"total_pages": 0},
        text_content=(
            "Statement of Work\n"
            "Estimated Start Date: January 4, 2027\n"
            "Estimated Completion Date: January 15, 2027\n"
        ),
    )
    start_dt, warning = extract_stated_award_date([doc])
    end_dt = extract_stated_end_date([doc])
    assert start_dt == date(2027, 1, 4)
    assert warning is None
    assert end_dt == date(2027, 1, 15)


def test_extract_stated_end_date_returns_none_when_absent():
    doc = ExtractedDocument(
        file_name="sow.pdf",
        file_path="sow.pdf",
        file_type="pdf",
        metadata={"total_pages": 0},
        text_content="Statement of Work\nEstimated Start Date: January 4, 2027\n",
    )
    assert extract_stated_end_date([doc]) is None


def test_milestones_extractor_handles_empty_and_discrete_milestones():
    doc_no_ms = ExtractedDocument(
        file_name="sow_no_milestones.pdf",
        file_path="sow_no_milestones.pdf",
        file_type="pdf",
        metadata={"total_pages": 0},
        text_content="Estimated Start Date: January 4, 2027. Estimated Completion Date: January 15, 2027.",
    )
    extractor = MilestonesDomainExtractor()

    mock_empty_llm = MagicMock()
    mock_empty_llm.generate_structured.return_value = MilestonesExtraction(milestones=[])
    res_empty = extractor.extract([doc_no_ms], mock_empty_llm)
    assert res_empty.milestones == []
    assert "empty list" in mock_empty_llm.generate_structured.call_args.kwargs["prompt"]

    doc_with_ms = ExtractedDocument(
        file_name="sow_with_milestones.pdf",
        file_path="sow_with_milestones.pdf",
        file_type="pdf",
        metadata={"total_pages": 0},
        text_content="Milestone 1 — Discovery Complete: January 29, 2027.",
    )
    stated_ms = Milestone(
        id="M1",
        description="Discovery Complete",
        external_date=date(2027, 1, 29),
    )
    mock_ms_llm = MagicMock()
    mock_ms_llm.generate_structured.return_value = MilestonesExtraction(milestones=[stated_ms])
    res_ms = extractor.extract([doc_with_ms], mock_ms_llm)
    assert len(res_ms.milestones) == 1
    assert res_ms.milestones[0].id == "M1"
    assert res_ms.milestones[0].external_date == date(2027, 1, 29)


def test_map_deliverables_zero_milestones_binds_to_schedule_end_date():
    deliv = Deliverable(id="DEL-18", name="Estimated Timeline, Team Size and Effort", description="Est timeline")
    mapping, wp_to_ms, deliv_to_wp = map_deliverables_to_milestones_v2(
        deliverables=[deliv],
        milestones=[],
        work_packages=[],
        parsed_phases={},
        schedule_end_date=date(2027, 1, 15),
    )
    assert wp_to_ms == {}
    assert deliv_to_wp == {}
    ms_obj, basis, is_unmapped = mapping["DEL-18"]
    assert ms_obj.id == "MS-TBC"
    assert ms_obj.external_date == date(2027, 1, 15)
    assert "Contract end date" in basis
    assert is_unmapped is False


def test_builder_zero_milestones_binds_del18_to_jan_15_2027_with_sch07():
    baseline = StartupKitBaseline(
        project_name="Product Discovery",
        governance_tier="Partnered",
        contract_type="Fixed Bid",
        sow_awarded_date=date(2027, 1, 4),
        sow_end_date=date(2027, 1, 15),
        award_date_source=AWARD_DATE_SOURCE_STATED,
        charter=ProjectStartupCharter(delivery_manager="Alex Rivera"),
        milestones=[],
        deliverables=[
            Deliverable(
                id="DEL-18",
                name="Estimated Timeline, Team Size and Effort",
                description="Produce estimated timeline, team size, and effort breakdown.",
                owner="Delivery Manager",
            )
        ],
    )
    mock_llm = MagicMock()
    mock_llm.last_provider_info = {
        "provider": "anthropic",
        "matches_default": True,
        "selection": "primary",
    }
    mock_llm.generate_structured.return_value = DeliverableTaskPlan(
        deliverable_id="DEL-18",
        tasks=[
            PlannedTask(
                task_id="T1",
                name="Draft timeline and staffing model",
                owner_role="Delivery Manager",
                duration_p50_days=3.0,
                duration_p80_days=4.0,
            ),
            PlannedTask(
                task_id="T2",
                name="Review effort estimate",
                owner_role="Talent PM",
                depends_on=["T1"],
                duration_p50_days=2.0,
                duration_p80_days=3.0,
            ),
        ],
    )

    wb = build_workbook_model(baseline, llm_client=mock_llm, require_task_planning=True)
    assert baseline.milestones == []
    del18_rows = [r for r in wb.wbs_rows if r.element_type == "Deliverable" and r.deliverable_id == "DEL-18"]
    assert len(del18_rows) == 1
    assert del18_rows[0].planned_start == date(2027, 1, 4)
    assert del18_rows[0].planned_finish == date(2027, 1, 15)


def test_builder_zero_milestones_without_end_date_does_not_crash():
    baseline = StartupKitBaseline(
        project_name="No Dates Discovery",
        governance_tier="Partnered",
        contract_type="Fixed Bid",
        charter=ProjectStartupCharter(delivery_manager="Alex Rivera"),
        milestones=[],
        deliverables=[
            Deliverable(id="DEL-01", name="Discovery Summary", description="Summary report"),
        ],
    )
    wb = build_workbook_model(baseline, llm_client=None, require_task_planning=False)
    assert baseline.milestones == []
    del_rows = [r for r in wb.wbs_rows if r.element_type == "Deliverable" and r.deliverable_id == "DEL-01"]
    assert len(del_rows) == 1
    assert del_rows[0].planned_finish is None


def test_aggregator_buffer_floor_warns_and_leaves_buffer_unset(caplog):
    agg = BaselineAggregator()
    with caplog.at_level(logging.WARNING, logger="src.llm.aggregator"):
        baseline = agg.aggregate(
            charter=CharterExtraction(project_name="Tight Milestone", governance_tier="Partnered"),
            deliverables_ext=DeliverablesExtraction(
                deliverables=[Deliverable(id="DEL-01", name="Output", description="Output")]
            ),
            milestones_ext=MilestonesExtraction(
                milestones=[
                    Milestone(
                        id="M1",
                        description="Early milestone",
                        external_date=date(2027, 1, 4),
                        internal_buffer_date=None,
                    )
                ]
            ),
            raid_ext=RAIDExtraction(items=[]),
            sow_awarded_date=date(2027, 1, 4),
            sow_end_date=date(2027, 1, 15),
            award_date_source=AWARD_DATE_SOURCE_STATED,
        )

    assert baseline.milestones[0].internal_buffer_date is None
    assert baseline.sow_end_date == date(2027, 1, 15)
    assert any("MDL-01" in rec.message and "2026-12-28" in rec.message for rec in caplog.records)
    assert any(
        "M1" in q and "2026-12-28" in q and "2027-01-04" in q and "[CONFIRMATION REQUIRED]" in q
        for q in baseline.open_questions
    )


def test_aggregator_buffer_sets_normally_when_above_floor():
    agg = BaselineAggregator()
    baseline = agg.aggregate(
        charter=CharterExtraction(project_name="Normal Milestone", governance_tier="Partnered"),
        deliverables_ext=DeliverablesExtraction(
            deliverables=[Deliverable(id="DEL-01", name="Output", description="Output")]
        ),
        milestones_ext=MilestonesExtraction(
            milestones=[
                Milestone(
                    id="M1",
                    description="Later milestone",
                    external_date=date(2027, 1, 20),
                    internal_buffer_date=None,
                )
            ]
        ),
        raid_ext=RAIDExtraction(items=[]),
        sow_awarded_date=date(2027, 1, 4),
        award_date_source=AWARD_DATE_SOURCE_STATED,
    )
    assert baseline.milestones[0].internal_buffer_date == date(2027, 1, 13)


def test_builder_raises_specific_error_on_inverted_deliverable_window():
    baseline = StartupKitBaseline(
        project_name="Inverted Window",
        governance_tier="Partnered",
        contract_type="Fixed Bid",
        sow_awarded_date=date(2027, 1, 4),
        award_date_source=AWARD_DATE_SOURCE_STATED,
        charter=ProjectStartupCharter(delivery_manager="Alex Rivera"),
        milestones=[
            Milestone(
                id="M1",
                description="Bad milestone buffer",
                external_date=date(2027, 1, 4),
                internal_buffer_date=date(2026, 12, 28),
            )
        ],
        deliverables=[
            Deliverable(id="DEL-18", name="Estimated Timeline, Team Size and Effort", description="Est timeline"),
        ],
    )
    # Must fire even without SCH-07 (llm_client=None, require_task_planning=False)
    with pytest.raises(ValueError) as exc_info:
        build_workbook_model(baseline, llm_client=None, require_task_planning=False)

    msg = str(exc_info.value)
    assert "M1" in msg
    assert "2026-12-28" in msg
    assert "2027-01-04" in msg
    assert "Inverted deliverable window" in msg
