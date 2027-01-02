"""Test WBS task owners: every generated task uses the unassigned placeholder."""

from datetime import date
from src.generators.pmo_workbook.builder import build_workbook_model
from src.generators.pmo_workbook.task_planning import UNASSIGNED_OWNER_PLACEHOLDER


def test_v3_task_owners(arc_baseline):
    model = build_workbook_model(arc_baseline, start_date=date(2026, 10, 5))

    task_rows = [w for w in model.wbs_rows if w.level == 4]
    assert len(task_rows) == 156

    for t in task_rows:
        assert t.owner == UNASSIGNED_OWNER_PLACEHOLDER, (
            f"Unexpected owner {t.owner!r} for task {t.wbs_code} ({t.name}); "
            f"expected {UNASSIGNED_OWNER_PLACEHOLDER!r}"
        )
