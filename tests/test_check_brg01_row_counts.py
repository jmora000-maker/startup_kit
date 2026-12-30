"""Unit tests for the manual read-only BRG-01 Cloud SQL row-count verification script."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from scripts import check_brg01_row_counts


def _make_mock_engine() -> tuple[MagicMock, MagicMock]:
    engine = MagicMock()
    connection = MagicMock()
    connect_cm = MagicMock()
    connect_cm.__enter__.return_value = connection
    connect_cm.__exit__.return_value = False
    engine.connect.return_value = connect_cm
    return engine, connection


def test_main_queries_all_tables_and_recent_runs_and_logs_results(caplog):
    engine, connection = _make_mock_engine()
    expected_counts = {
        "project_baselines": 3,
        "schedule_rows": 42,
        "schedule_row_predecessors": 18,
        "deck_snapshots": 6,
        "change_log": 9,
    }
    recent_rows = [
        ("run-003", datetime(2026, 12, 30, 14, 0, 0, tzinfo=timezone.utc)),
        ("run-002", datetime(2026, 12, 29, 12, 30, 0, tzinfo=timezone.utc)),
    ]
    executed_sql: list[str] = []

    def _fake_execute(stmt, params=None):
        del params
        sql = str(stmt)
        executed_sql.append(sql)
        result = MagicMock()
        if sql.startswith("SELECT COUNT(*) FROM "):
            table_name = sql.removeprefix("SELECT COUNT(*) FROM ").strip()
            result.scalar_one.return_value = expected_counts[table_name]
            return result
        if "FROM project_baselines ORDER BY created_at DESC LIMIT 5" in sql:
            result.all.return_value = recent_rows
            return result
        raise AssertionError(f"Unexpected SQL executed: {sql}")

    connection.execute.side_effect = _fake_execute

    with (
        caplog.at_level(logging.INFO, logger="brg01_row_counts"),
        patch("scripts.check_brg01_row_counts.get_cloud_sql_engine", return_value=engine) as mock_get_engine,
        patch("scripts.check_brg01_row_counts.close_cloud_sql_connector") as mock_close,
        patch("scripts.check_brg01_row_counts.sys.stderr.flush") as mock_flush,
    ):
        exit_code = check_brg01_row_counts.main()

    assert exit_code == 0
    mock_get_engine.assert_called_once_with(pool_size=1, max_overflow=0)
    engine.begin.assert_not_called()
    assert executed_sql == [
        "SELECT COUNT(*) FROM project_baselines",
        "SELECT COUNT(*) FROM schedule_rows",
        "SELECT COUNT(*) FROM schedule_row_predecessors",
        "SELECT COUNT(*) FROM deck_snapshots",
        "SELECT COUNT(*) FROM change_log",
        "SELECT run_id, created_at FROM project_baselines ORDER BY created_at DESC LIMIT 5",
    ]
    for table_name, count in expected_counts.items():
        assert f"Row count for {table_name}: {count}" in caplog.text
    assert "Recent project_baselines runs (limit 5): 2 row(s) returned." in caplog.text
    for run_id, created_at in recent_rows:
        assert f"Recent run: run_id={run_id}, created_at={created_at}" in caplog.text
    assert "BRG-01 row-count verification completed successfully." in caplog.text
    engine.dispose.assert_called_once_with()
    mock_close.assert_called_once_with()
    mock_flush.assert_called_once_with()


def test_main_handles_empty_recent_runs(caplog):
    engine, connection = _make_mock_engine()

    def _fake_execute(stmt, params=None):
        del params
        sql = str(stmt)
        result = MagicMock()
        if sql.startswith("SELECT COUNT(*) FROM "):
            result.scalar_one.return_value = 0
            return result
        if "FROM project_baselines ORDER BY created_at DESC LIMIT 5" in sql:
            result.all.return_value = []
            return result
        raise AssertionError(f"Unexpected SQL executed: {sql}")

    connection.execute.side_effect = _fake_execute

    with (
        caplog.at_level(logging.INFO, logger="brg01_row_counts"),
        patch("scripts.check_brg01_row_counts.get_cloud_sql_engine", return_value=engine),
        patch("scripts.check_brg01_row_counts.close_cloud_sql_connector") as mock_close,
    ):
        exit_code = check_brg01_row_counts.main()

    assert exit_code == 0
    for table_name in check_brg01_row_counts.BRG01_TABLES:
        assert f"Row count for {table_name}: 0" in caplog.text
    assert "Recent project_baselines runs (limit 5): 0 row(s) returned." in caplog.text
    engine.dispose.assert_called_once_with()
    mock_close.assert_called_once_with()


def test_main_returns_nonzero_and_disposes_engine_when_query_fails(caplog):
    engine, connection = _make_mock_engine()
    connection.execute.side_effect = RuntimeError("permission denied")

    with (
        caplog.at_level(logging.ERROR, logger="brg01_row_counts"),
        patch("scripts.check_brg01_row_counts.get_cloud_sql_engine", return_value=engine),
        patch("scripts.check_brg01_row_counts.close_cloud_sql_connector") as mock_close,
        patch("scripts.check_brg01_row_counts.sys.stderr.flush") as mock_flush,
    ):
        exit_code = check_brg01_row_counts.main()

    assert exit_code == 1
    assert "query table row counts" in caplog.text
    assert "permission denied" in caplog.text
    engine.dispose.assert_called_once_with()
    mock_close.assert_called_once_with()
    mock_flush.assert_called_once_with()
