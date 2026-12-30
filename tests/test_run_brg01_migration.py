"""Unit tests for the manual BRG-01 Cloud SQL migration runner script."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, call, patch

from scripts import run_brg01_migration


EXPECTED_GRANTS = [
    'GRANT USAGE ON SCHEMA public TO "cloudrun-sa@toptal-delivery-apps.iam"',
    'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "cloudrun-sa@toptal-delivery-apps.iam"',
    'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "cloudrun-sa@toptal-delivery-apps.iam"',
    'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "cloudrun-sa@toptal-delivery-apps.iam"',
    'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "cloudrun-sa@toptal-delivery-apps.iam"',
]


def _make_mock_engine() -> tuple[MagicMock, MagicMock]:
    engine = MagicMock()
    connection = MagicMock()
    begin_cm = MagicMock()
    begin_cm.__enter__.return_value = connection
    begin_cm.__exit__.return_value = False
    engine.begin.return_value = begin_cm
    engine.connect.return_value = begin_cm
    return engine, connection


def test_build_grant_statements_matches_documented_sql():
    stmts = run_brg01_migration.build_grant_statements("cloudrun-sa@toptal-delivery-apps.iam")
    assert stmts == EXPECTED_GRANTS


def test_build_grant_statements_escapes_embedded_double_quotes():
    stmts = run_brg01_migration.build_grant_statements('weird"user@proj.iam')
    assert stmts[0] == 'GRANT USAGE ON SCHEMA public TO "weird""user@proj.iam"'


def test_run_alembic_upgrade_invokes_python_api_and_reenables_logger():
    fake_cfg = MagicMock()
    root_logger = logging.getLogger()
    orig_root_level = root_logger.level
    orig_logger_level = run_brg01_migration.logger.level

    def _simulate_file_config(cfg, revision):
        assert cfg is fake_cfg
        assert revision == "head"
        run_brg01_migration.logger.disabled = True
        root_logger.setLevel(logging.WARNING)

    try:
        with (
            patch("scripts.run_brg01_migration.Config", return_value=fake_cfg) as mock_cfg_cls,
            patch("scripts.run_brg01_migration.command.upgrade", side_effect=_simulate_file_config) as mock_upgrade,
        ):
            run_brg01_migration.run_alembic_upgrade()

        mock_cfg_cls.assert_called_once_with(str(run_brg01_migration.ALEMBIC_INI_PATH))
        mock_upgrade.assert_called_once_with(fake_cfg, "head")
        assert run_brg01_migration.logger.disabled is False
        assert run_brg01_migration.logger.level == logging.INFO
        assert root_logger.level == logging.INFO
    finally:
        root_logger.setLevel(orig_root_level)
        run_brg01_migration.logger.setLevel(orig_logger_level)


def test_main_runs_upgrade_then_grants_and_verifies_privileges_via_shared_engine(caplog):
    engine, connection = _make_mock_engine()
    order: list[str] = []
    verified_tables: list[dict[str, str]] = []

    def _fake_upgrade(cfg, revision):
        order.append("upgrade")
        assert revision == "head"

    def _fake_execute(stmt, params=None):
        sql = str(stmt)
        if "has_table_privilege" in sql:
            assert params is not None
            verified_tables.append(params)
            order.append(f"verify:{params['table_name']}")
            result = MagicMock()
            result.one.return_value = (True, True)
            return result
        order.append(sql)
        return MagicMock()

    connection.execute.side_effect = _fake_execute

    with (
        caplog.at_level(logging.INFO, logger="brg01_migration"),
        patch("scripts.run_brg01_migration.Config", return_value=MagicMock()),
        patch("scripts.run_brg01_migration.command.upgrade", side_effect=_fake_upgrade),
        patch(
            "scripts.run_brg01_migration.resolve_iam_user",
            return_value="cloudrun-sa@toptal-delivery-apps.iam",
        ),
        patch("scripts.run_brg01_migration.get_cloud_sql_engine", return_value=engine) as mock_get_engine,
        patch("scripts.run_brg01_migration.close_cloud_sql_connector") as mock_close,
        patch("scripts.run_brg01_migration.sys.stderr.flush") as mock_flush,
    ):
        exit_code = run_brg01_migration.main()

    assert exit_code == 0
    mock_get_engine.assert_called_once_with(pool_size=1, max_overflow=0)
    expected_verify_order = [f"verify:{t}" for t in run_brg01_migration.BRG01_TABLES]
    assert order == ["upgrade", *EXPECTED_GRANTS, *expected_verify_order]
    assert verified_tables == [
        {"iam_user": "cloudrun-sa@toptal-delivery-apps.iam", "table_name": t}
        for t in run_brg01_migration.BRG01_TABLES
    ]
    assert "Step 2/2: Running 5 GRANT statements" in caplog.text
    assert "Step 2/2 complete: 5/5 GRANT statements executed" in caplog.text
    for table_name in run_brg01_migration.BRG01_TABLES:
        assert (
            f"Verified: cloudrun-sa@toptal-delivery-apps.iam has SELECT+INSERT on {table_name}: True"
            in caplog.text
        )
    engine.dispose.assert_called_once_with()
    mock_close.assert_called_once_with()
    mock_flush.assert_called_once_with()


def test_main_returns_nonzero_and_logs_false_when_privilege_missing(caplog):
    engine, connection = _make_mock_engine()

    def _fake_execute(stmt, params=None):
        sql = str(stmt)
        if "has_table_privilege" in sql:
            assert params is not None
            result = MagicMock()
            if params["table_name"] == "change_log":
                result.one.return_value = (True, False)
            else:
                result.one.return_value = (True, True)
            return result
        return MagicMock()

    connection.execute.side_effect = _fake_execute

    with (
        caplog.at_level(logging.INFO, logger="brg01_migration"),
        patch("scripts.run_brg01_migration.Config", return_value=MagicMock()),
        patch("scripts.run_brg01_migration.command.upgrade"),
        patch(
            "scripts.run_brg01_migration.resolve_iam_user",
            return_value="cloudrun-sa@toptal-delivery-apps.iam",
        ),
        patch("scripts.run_brg01_migration.get_cloud_sql_engine", return_value=engine),
        patch("scripts.run_brg01_migration.close_cloud_sql_connector") as mock_close,
    ):
        exit_code = run_brg01_migration.main()

    assert exit_code == 1
    assert (
        "Verified: cloudrun-sa@toptal-delivery-apps.iam has SELECT+INSERT on change_log: False (SELECT=True, INSERT=False)"
        in caplog.text
    )
    assert "verify IAM table privileges" in caplog.text
    engine.dispose.assert_called_once_with()
    mock_close.assert_called_once_with()


def test_main_returns_nonzero_and_logs_step_when_alembic_fails(caplog):
    with (
        caplog.at_level(logging.ERROR, logger="brg01_migration"),
        patch("scripts.run_brg01_migration.Config", return_value=MagicMock()),
        patch("scripts.run_brg01_migration.command.upgrade", side_effect=RuntimeError("migration boom")),
        patch("scripts.run_brg01_migration.get_cloud_sql_engine") as mock_get_engine,
        patch("scripts.run_brg01_migration.close_cloud_sql_connector") as mock_close,
    ):
        exit_code = run_brg01_migration.main()

    assert exit_code == 1
    mock_get_engine.assert_not_called()
    mock_close.assert_called_once_with()
    assert "alembic upgrade head" in caplog.text
    assert "migration boom" in caplog.text


def test_main_returns_nonzero_and_disposes_engine_when_grant_fails(caplog):
    engine, connection = _make_mock_engine()
    connection.execute.side_effect = RuntimeError("permission denied")

    with (
        caplog.at_level(logging.ERROR, logger="brg01_migration"),
        patch("scripts.run_brg01_migration.Config", return_value=MagicMock()),
        patch("scripts.run_brg01_migration.command.upgrade"),
        patch(
            "scripts.run_brg01_migration.resolve_iam_user",
            return_value="cloudrun-sa@toptal-delivery-apps.iam",
        ),
        patch("scripts.run_brg01_migration.get_cloud_sql_engine", return_value=engine),
        patch("scripts.run_brg01_migration.close_cloud_sql_connector") as mock_close,
    ):
        exit_code = run_brg01_migration.main()

    assert exit_code == 1
    engine.dispose.assert_called_once_with()
    mock_close.assert_called_once_with()
    assert "apply IAM grants" in caplog.text
    assert "permission denied" in caplog.text
