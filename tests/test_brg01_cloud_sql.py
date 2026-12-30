"""Tests for BRG-01 Cloud SQL persistence, ORM/Alembic schema, and hook-point wiring."""

from __future__ import annotations

import logging
import subprocess
import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.cloud.sql.connector import IPTypes
from sqlalchemy.schema import CreateTable
from sqlalchemy.dialects import postgresql

from src.core.models import (
    GateDecision,
    GovernanceContext,
    ProjectStartupCharter,
    StartupKitBaseline,
)
from src.generators.client_deck.spec import (
    ClientDeckModel,
    Slide1Model as ClientSlide1Model,
    Slide5Model as ClientSlide5Model,
    Slide6Model as ClientSlide6Model,
    Slide12Model as ClientSlide12Model,
    Slide15Model as ClientSlide15Model,
)
from src.generators.client_deck.trace import ClientDeckTraceManifest
from src.generators.governance_deck.spec import (
    GovernanceDeckModel,
    Slide1Model,
    Slide13WhyModel,
    Slide14DeliverModel,
    Slide18RisksModel,
    Slide19NextStepsModel,
)
from src.generators.governance_deck.trace import (
    GovernanceDeckTraceManifest,
    TraceRef,
)
from src.generators.pmo_workbook.rows import ScheduleRow, WorkbookModel
from src.review_ui import facts as review_facts
from src.storage import cloud_sql_client
from src.storage.cloud_sql_models import (
    Base,
    ChangeLogRecord,
    DeckSnapshotRecord,
    ProjectBaselineRecord,
    ScheduleRowPredecessorRecord,
    ScheduleRowRecord,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeSession:
    """Minimal SQLAlchemy Session stand-in that records merged/added ORM instances."""

    def __init__(self) -> None:
        self.merged: list[object] = []
        self.added: list[object] = []

    def merge(self, obj: object) -> object:
        self.merged.append(obj)
        return obj

    def add(self, obj: object) -> None:
        self.added.append(obj)


def _make_sample_baseline(
    *,
    project_name: str = "Acme Platform",
    approver_name: str = "Jane Approver",
    sow_awarded_date: str = "2026-01-10",
    original_sow_start_date: str = "2026-02-01",
    readiness_score: float = 92.5,
) -> StartupKitBaseline:
    return StartupKitBaseline(
        project_name=project_name,
        governance_tier="Partnered",
        contract_type="Fixed Fee",
        governance_context=GovernanceContext(
            project_name=project_name,
            governance_tier="Partnered",
            contract_type="Fixed Fee",
            client_name="Acme Corp",
            delivery_manager="Alex DM",
            talent_pm="Pat PM",
            pmo_lead="Morgan PMO",
        ),
        charter=ProjectStartupCharter(
            project_name=project_name,
            client_name="Acme Corp",
            delivery_manager="Alex DM",
            talent_pm="Pat PM",
            pmo_lead="Morgan PMO",
        ),
        gate_decision=GateDecision(
            gate_decision_status="Approved",
            approver_name=approver_name,
            approval_date="2026-01-15",
        ),
        readiness_score=readiness_score,
        readiness_breakdown={"completeness": 95.0, "evidence": 90.0},
        workflow_state="Approved for Mobilize",
        sow_awarded_date=sow_awarded_date,
        original_sow_start_date=original_sow_start_date,
        kit_drafted_date="2026-01-12",
        sla_met=True,
        author_name="Sam Author",
        approver_name=approver_name,
        concurring_approver_name="Chris Concur",
        segregation_of_duties_verified=True,
    )


def _make_sample_workbook_result(tmp_path: Path) -> SimpleNamespace:
    wb_path = tmp_path / "Acme_Project_Delivery_Workbook.xlsx"
    wb_path.write_bytes(b"xlsx")
    wb_model = WorkbookModel(
        project_name="Acme Platform",
        client_name="Acme Corp",
        contract_type="Fixed Fee",
        talent_pm="Pat PM",
        delivery_manager="Alex DM",
        start_date=date(2026, 2, 16),
        start_date_basis="Caller override",
        generation_date=date(2026, 1, 20),
        schedule_rows=[
            ScheduleRow(
                wbs_code="1.0",
                row_type="Workstream",
                workstream="Discovery",
                milestone_id="",
                name="Discovery Workstream",
                scope="All discovery",
                owner="Alex DM",
                planned_start=date(2026, 2, 16),
                planned_finish=date(2026, 3, 2),
                internal_buffer_date=None,
                external_date=None,
                date_basis="Baseline",
                status="Planned",
                predecessor="",
                client_prerequisites="",
                critical_path_assumptions="",
                linked_deliverables="DEL-1",
                sow_stories="SOW-1",
                linked_raid_ids="RSK-1",
                source="SOW",
                notes="",
                outline_level=0,
                child_row_range=(2, 3),
            ),
            ScheduleRow(
                wbs_code="1.1",
                row_type="Milestone",
                workstream="Discovery",
                milestone_id="M1",
                name="Kickoff Complete",
                scope="Kickoff",
                owner="Pat PM",
                planned_start=date(2026, 2, 16),
                planned_finish=date(2026, 2, 23),
                internal_buffer_date=date(2026, 2, 20),
                external_date=date(2026, 2, 23),
                date_basis="Baseline",
                status="Planned",
                predecessor="M0, M-INIT, M0",
                client_prerequisites="Access granted",
                critical_path_assumptions="Team ready",
                linked_deliverables="DEL-1",
                sow_stories="SOW-1",
                linked_raid_ids="RSK-1",
                source="SOW",
                notes="First milestone",
                outline_level=1,
            ),
        ],
        has_synthetic_sow_references=True,
        timeline_truncated=False,
        evidence_flags=["Flag A"],
        flagged_evidence_deliverables={"DEL-1"},
    )
    return SimpleNamespace(
        file_path=wb_path,
        schedule_rows=2,
        wbs_rows=2,
        task_rows=0,
        raid_rows=1,
        unmapped_deliverables=0,
        workstreams_count=1,
        milestones_count=1,
        checkpoints_count=0,
        excluded_items=0,
        evidence_flags=1,
        model=wb_model,
    )


def _make_sample_gov_deck_result(tmp_path: Path) -> SimpleNamespace:
    deck_path = tmp_path / "Acme_PS_Governance_Kickoff.pptx"
    manifest_path = tmp_path / "Acme_PS_Governance_Kickoff.trace.json"
    deck_path.write_bytes(b"pptx")
    manifest_path.write_text("{}", encoding="utf-8")
    manifest = GovernanceDeckTraceManifest(project_name="Acme Platform")
    manifest.add(
        slide=1,
        shape="title",
        element="project_name",
        displayed_value="Acme Platform",
        traces=[TraceRef(artifact="baseline", locator="$.project_name", key="project_name", field="project_name")],
    )
    model = GovernanceDeckModel(
        project_name="Acme Platform",
        contract_type="Fixed Fee",
        slide1=Slide1Model(client_name="Acme Corp", project_name="Acme Platform"),
        slide13=Slide13WhyModel(
            why_are_we_doing_this="Modernize",
            what_problem_are_we_solving="Legacy debt",
            what_does_success_look_like="Fast delivery",
        ),
        slide14=Slide14DeliverModel(),
        slide18=Slide18RisksModel(),
        slide19=Slide19NextStepsModel(),
        manifest=manifest,
    )
    return SimpleNamespace(
        file_path=deck_path,
        manifest_path=manifest_path,
        slides_count=19,
        trace_entries_count=1,
        model=model,
    )


def _make_sample_client_deck_result(tmp_path: Path) -> SimpleNamespace:
    deck_path = tmp_path / "Acme_Client_Kickoff_Deck.pptx"
    manifest_path = tmp_path / "Acme_Client_Kickoff_Deck.trace.json"
    deck_path.write_bytes(b"pptx")
    manifest_path.write_text("{}", encoding="utf-8")
    manifest = ClientDeckTraceManifest(project_name="Acme Platform")
    model = ClientDeckModel(
        project_name="Acme Platform",
        contract_type="Fixed Fee",
        slide1=ClientSlide1Model(client_name="Acme Corp", project_name="Acme Platform"),
        slide5=ClientSlide5Model(
            why_are_we_doing_this="Modernize",
            what_problem_are_we_solving="Legacy debt",
            what_does_success_look_like="Fast delivery",
        ),
        slide6=ClientSlide6Model(),
        slide12=ClientSlide12Model(),
        slide15=ClientSlide15Model(),
        manifest=manifest,
    )
    return SimpleNamespace(
        file_path=deck_path,
        manifest_path=manifest_path,
        slides_count=15,
        trace_entries_count=0,
        model=model,
    )


def _make_fake_storage(run: SimpleNamespace) -> MagicMock:
    storage = MagicMock()
    storage.get_run.return_value = run
    storage.put_generated_files.side_effect = lambda _run_id, paths: {
        p.name: f"gs://test-bucket/{_run_id}/{p.name}" for p in paths
    }
    return storage


class TestAlembicMigrationAndModels:
    def test_alembic_upgrade_offline_postgres_sql_contains_all_tables_and_constraints(self):
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        sql = proc.stdout

        for table in (
            "project_baselines",
            "schedule_rows",
            "schedule_row_predecessors",
            "deck_snapshots",
            "change_log",
        ):
            assert f"CREATE TABLE {table} (" in sql

        assert "PRIMARY KEY (run_id)" in sql
        assert "PRIMARY KEY (run_id, wbs_code)" in sql
        assert "PRIMARY KEY (run_id, wbs_code, predecessor_ref)" in sql
        assert "ck_schedule_rows_row_type" in sql
        assert "ix_schedule_rows_run_id_row_type" in sql
        assert "ix_schedule_rows_run_id_milestone_id" in sql
        assert "fk_schedule_row_predecessors_schedule_row" in sql
        assert "ON DELETE CASCADE" in sql
        assert "uq_deck_snapshots_run_id_deck_kind" in sql
        assert "ck_deck_snapshots_deck_kind" in sql
        assert "ix_change_log_run_id_created_at_desc" in sql
        assert "ix_change_log_entity_type_entity_key" in sql
        assert "snapshot_id BIGSERIAL NOT NULL" in sql
        assert "change_id BIGSERIAL NOT NULL" in sql
        assert "child_row_range" not in sql

    def test_alembic_downgrade_offline_postgres_sql_drops_all_tables(self):
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "0001_initial_brg01_schema:base", "--sql"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        sql = proc.stdout
        for table in (
            "change_log",
            "deck_snapshots",
            "schedule_row_predecessors",
            "schedule_rows",
            "project_baselines",
        ):
            assert f"DROP TABLE {table}" in sql

    def test_orm_metadata_matches_expected_columns(self):
        table_names = set(Base.metadata.tables.keys())
        assert table_names == {
            "project_baselines",
            "schedule_rows",
            "schedule_row_predecessors",
            "deck_snapshots",
            "change_log",
        }
        assert "child_row_range" not in Base.metadata.tables["schedule_rows"].columns
        ddl = str(CreateTable(Base.metadata.tables["project_baselines"]).compile(dialect=postgresql.dialect()))
        assert "JSONB" in ddl
        assert "NUMERIC(5, 2)" in ddl


class TestCloudSqlConnectionConfig:
    def test_resolve_iam_user_defaults_and_strips_gserviceaccount_suffix(self):
        assert cloud_sql_client.resolve_iam_user() == "cloudrun-sa@toptal-delivery-apps.iam"
        assert (
            cloud_sql_client.resolve_iam_user("cloudrun-sa@toptal-delivery-apps.iam.gserviceaccount.com")
            == "cloudrun-sa@toptal-delivery-apps.iam"
        )

    def test_resolve_instance_connection_name_uses_project_region_instance(self):
        assert (
            cloud_sql_client.resolve_instance_connection_name()
            == "toptal-delivery-apps:us-east1:pg16-private"
        )
        assert (
            cloud_sql_client.resolve_instance_connection_name(instance_connection_name="custom:us-central1:pg")
            == "custom:us-central1:pg"
        )

    def test_build_pg8000_creator_uses_iam_auth_and_private_ip(self):
        fake_connector = MagicMock()
        creator = cloud_sql_client.build_pg8000_creator(
            instance_connection_name="toptal-delivery-apps:us-east1:pg16-private",
            user="cloudrun-sa@toptal-delivery-apps.iam",
            db="startup_kit",
            connector=fake_connector,
        )
        creator()
        fake_connector.connect.assert_called_once_with(
            "toptal-delivery-apps:us-east1:pg16-private",
            "pg8000",
            user="cloudrun-sa@toptal-delivery-apps.iam",
            db="startup_kit",
            enable_iam_auth=True,
            ip_type=IPTypes.PRIVATE,
            timeout=cloud_sql_client.CLOUD_SQL_CONNECT_TIMEOUT_SECONDS,
        )

    def test_get_connector_uses_lazy_strategy_and_short_timeout(self):
        assert 5 <= cloud_sql_client.CLOUD_SQL_CONNECT_TIMEOUT_SECONDS <= 10
        fake_connector = MagicMock()
        with (
            patch.object(cloud_sql_client, "_connector", None),
            patch("src.storage.cloud_sql_client.Connector", return_value=fake_connector) as mock_ctor,
        ):
            conn = cloud_sql_client._get_connector()
        assert conn is fake_connector
        mock_ctor.assert_called_once_with(
            refresh_strategy="LAZY",
            timeout=cloud_sql_client.CLOUD_SQL_CONNECT_TIMEOUT_SECONDS,
        )


class TestPersistenceHelpers:
    def test_parse_predecessors_trims_and_deduplicates_preserving_order(self):
        assert cloud_sql_client.parse_predecessors("") == []
        assert cloud_sql_client.parse_predecessors("M1,  M2 , M1, , M3") == [
            ("M1", 0),
            ("M2", 1),
            ("M3", 2),
        ]

    def test_coerce_date_handles_iso_and_non_iso_values(self):
        assert cloud_sql_client._coerce_date(date(2026, 2, 1)) == date(2026, 2, 1)
        assert cloud_sql_client._coerce_date(datetime(2026, 2, 1, 14, 30, tzinfo=timezone.utc)) == date(2026, 2, 1)
        assert cloud_sql_client._coerce_date("2026-02-01") == date(2026, 2, 1)
        assert cloud_sql_client._coerce_date("2026-02-01T10:00:00Z") == date(2026, 2, 1)
        assert cloud_sql_client._coerce_date("TBD") is None
        assert cloud_sql_client._coerce_date("") is None

    def test_persist_approved_run_to_session_maps_all_five_tables(self, tmp_path: Path):
        unshifted_baseline = _make_sample_baseline(original_sow_start_date="2026-02-01")
        shifted_baseline = _make_sample_baseline(original_sow_start_date="2026-02-16")
        run = SimpleNamespace(
            run_id="run-123",
            project_name="Acme Platform",
            state="approved",
            created_at=datetime(2026, 1, 19, 9, 0, tzinfo=timezone.utc),
            outputs={"kit": True, "workbook": True, "slides": True, "client_deck": True},
            baseline=unshifted_baseline.model_dump(mode="json"),
            validation_report=None,
        )
        wb_res = _make_sample_workbook_result(tmp_path)
        gov_res = _make_sample_gov_deck_result(tmp_path)
        client_res = _make_sample_client_deck_result(tmp_path)
        result = SimpleNamespace(
            baseline=shifted_baseline,
            workbook=wb_res,
            governance_deck=gov_res,
            slides=gov_res,
            client_deck=client_res,
            validation_report=None,
        )
        refs = {
            wb_res.file_path.name: "gs://b/wb.xlsx",
            gov_res.file_path.name: "gs://b/gov.pptx",
            gov_res.manifest_path.name: "gs://b/gov.trace.json",
            client_res.file_path.name: "gs://b/client.pptx",
            client_res.manifest_path.name: "gs://b/client.trace.json",
        }
        session = _FakeSession()

        summary = cloud_sql_client.persist_approved_run_to_session(
            session,  # type: ignore[arg-type]
            run_id="run-123",
            run=run,
            baseline=unshifted_baseline,
            result=result,
            references=refs,
            start_date=date(2026, 2, 16),
        )

        assert summary == {
            "run_id": "run-123",
            "used_result_baseline": True,
            "schedule_rows_written": 2,
            "predecessors_written": 2,
            "decks_written": ["governance", "client"],
        }

        baselines = [o for o in session.merged if isinstance(o, ProjectBaselineRecord)]
        assert len(baselines) == 1
        b = baselines[0]
        assert b.run_id == "run-123"
        assert b.original_sow_start_date == date(2026, 2, 16)  # shifted result.baseline
        assert b.readiness_score == Decimal("92.50")
        assert b.client_name == "Acme Corp"
        assert b.artifact_refs == refs
        assert b.workbook_summary is not None
        assert b.workbook_summary["has_synthetic_sow_references"] is True

        sched_rows = [o for o in session.merged if isinstance(o, ScheduleRowRecord)]
        assert len(sched_rows) == 2
        assert sched_rows[0].wbs_code == "1.0"
        assert sched_rows[0].milestone_id is None  # "" stored as NULL
        assert sched_rows[1].milestone_id == "M1"
        assert sched_rows[1].sow_references == "SOW-1"

        preds = [o for o in session.merged if isinstance(o, ScheduleRowPredecessorRecord)]
        assert [(p.predecessor_ref, p.position) for p in preds] == [("M0", 0), ("M-INIT", 1)]

        decks = [o for o in session.added if isinstance(o, DeckSnapshotRecord)]
        assert {d.deck_kind for d in decks} == {"governance", "client"}
        gov_deck = next(d for d in decks if d.deck_kind == "governance")
        assert "manifest" not in gov_deck.model_payload
        assert gov_deck.trace_manifest["entries_count"] == 1
        assert gov_deck.artifact_ref == "gs://b/gov.pptx"
        assert gov_deck.manifest_ref == "gs://b/gov.trace.json"

        logs = [o for o in session.added if isinstance(o, ChangeLogRecord)]
        assert len(logs) == 1
        assert logs[0].entity_type == "baseline"
        assert logs[0].action == "created"
        assert logs[0].actor == "Jane Approver"
        assert logs[0].source_system == "startup_kit"
        assert logs[0].changed_fields["used_result_baseline"] is True


class TestGenerateApprovedRunHook:
    def test_hook_skips_cloud_sql_entirely_when_backend_is_not_gcp(self):
        baseline = _make_sample_baseline()
        run = SimpleNamespace(
            run_id="run-local-skip",
            project_name="Acme Platform",
            state="approved",
            created_at=datetime(2026, 1, 19, 9, 0, tzinfo=timezone.utc),
            outputs={"kit": False, "checklist": False, "workbook": False, "slides": False, "client_deck": False, "scope_baseline": False},
            baseline=baseline.model_dump(mode="json"),
            validation_report=None,
        )
        fake_result = SimpleNamespace(
            kit_path=None,
            checklist_path=None,
            workbook=None,
            governance_deck=None,
            slides=None,
            client_deck=None,
            scope_baseline=None,
            scope_baseline_path=None,
            baseline=baseline,
            validation_report=None,
        )
        storage = _make_fake_storage(run)
        controller = MagicMock()
        controller.generate_from_baseline.return_value = fake_result

        with (
            patch("src.config.config.review_storage_backend", "local"),
            patch("src.storage.cloud_sql_client.persist_approved_run") as mock_persist,
            patch("src.storage.cloud_sql_client.Connector") as mock_ctor,
        ):
            refs, res = review_facts.generate_approved_run(
                "run-local-skip",
                storage=storage,
                controller=controller,
            )

        assert res is fake_result
        assert refs == {}
        storage.update_status.assert_called_once_with("run-local-skip", "generated", if_state="approved")
        mock_persist.assert_not_called()
        mock_ctor.assert_not_called()

    def test_hook_calls_persist_approved_run_with_shifted_result_baseline(self, tmp_path: Path):
        unshifted = _make_sample_baseline(original_sow_start_date="2026-02-01")
        shifted = _make_sample_baseline(original_sow_start_date="2026-02-16")
        run = SimpleNamespace(
            run_id="run-hook-1",
            project_name="Acme Platform",
            state="approved",
            created_at=datetime(2026, 1, 19, 9, 0, tzinfo=timezone.utc),
            outputs={"kit": False, "checklist": False, "workbook": True, "slides": True, "client_deck": True, "scope_baseline": False},
            baseline=unshifted.model_dump(mode="json"),
            validation_report=None,
        )
        wb_res = _make_sample_workbook_result(tmp_path)
        gov_res = _make_sample_gov_deck_result(tmp_path)
        client_res = _make_sample_client_deck_result(tmp_path)
        fake_result = SimpleNamespace(
            kit_path=None,
            checklist_path=None,
            workbook=wb_res,
            governance_deck=gov_res,
            slides=gov_res,
            client_deck=client_res,
            scope_baseline=None,
            scope_baseline_path=None,
            baseline=shifted,
            validation_report=None,
        )
        storage = _make_fake_storage(run)
        controller = MagicMock()
        controller.generate_from_baseline.return_value = fake_result

        with (
            patch("src.config.config.review_storage_backend", "gcp"),
            patch("src.storage.cloud_sql_client.persist_approved_run") as mock_persist,
        ):
            refs, res = review_facts.generate_approved_run(
                "run-hook-1",
                storage=storage,
                controller=controller,
                start_date=date(2026, 2, 16),
            )

        assert res is fake_result
        storage.update_status.assert_called_once_with("run-hook-1", "generated", if_state="approved")
        mock_persist.assert_called_once()
        kwargs = mock_persist.call_args.kwargs
        assert kwargs["run_id"] == "run-hook-1"
        assert kwargs["run"] is run
        assert kwargs["result"] is fake_result
        assert kwargs["result"].baseline is shifted
        assert kwargs["references"] == refs
        assert kwargs["start_date"] == date(2026, 2, 16)

    def test_result_baseline_none_falls_back_to_local_baseline(self):
        local_baseline = _make_sample_baseline(original_sow_start_date="2026-02-01")
        run = SimpleNamespace(
            run_id="run-fallback-1",
            project_name="Acme Platform",
            state="approved",
            created_at=datetime(2026, 1, 19, 9, 0, tzinfo=timezone.utc),
            outputs={"kit": False, "checklist": False, "workbook": False, "slides": False, "client_deck": False, "scope_baseline": False},
            baseline=local_baseline.model_dump(mode="json"),
            validation_report=None,
        )
        fake_result = SimpleNamespace(
            kit_path=None,
            checklist_path=None,
            workbook=None,
            governance_deck=None,
            slides=None,
            client_deck=None,
            scope_baseline=None,
            scope_baseline_path=None,
            baseline=None,
            validation_report=None,
        )
        storage = _make_fake_storage(run)
        controller = MagicMock()
        controller.generate_from_baseline.return_value = fake_result

        session = _FakeSession()
        session_factory = MagicMock()
        session_ctx = MagicMock()
        session_ctx.__enter__.return_value = session
        session_ctx.__exit__.return_value = False
        session.begin = MagicMock(return_value=MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False))
        session_factory.return_value = session_ctx

        with (
            patch("src.config.config.review_storage_backend", "gcp"),
            patch("src.storage.cloud_sql_client.get_session_factory", return_value=session_factory),
        ):
            review_facts.generate_approved_run(
                "run-fallback-1",
                storage=storage,
                controller=controller,
            )

        baselines = [o for o in session.merged if isinstance(o, ProjectBaselineRecord)]
        assert len(baselines) == 1
        assert baselines[0].original_sow_start_date == date(2026, 2, 1)
        logs = [o for o in session.added if isinstance(o, ChangeLogRecord)]
        assert len(logs) == 1
        assert logs[0].changed_fields["used_result_baseline"] is False

    def test_cloud_sql_failure_is_logged_and_does_not_fail_generate_approved_run(self, caplog):
        baseline = _make_sample_baseline()
        run = SimpleNamespace(
            run_id="run-fail-safe",
            project_name="Acme Platform",
            state="approved",
            created_at=datetime(2026, 1, 19, 9, 0, tzinfo=timezone.utc),
            outputs={"kit": False, "checklist": False, "workbook": False, "slides": False, "client_deck": False, "scope_baseline": False},
            baseline=baseline.model_dump(mode="json"),
            validation_report=None,
        )
        fake_result = SimpleNamespace(
            kit_path=None,
            checklist_path=None,
            workbook=None,
            governance_deck=None,
            slides=None,
            client_deck=None,
            scope_baseline=None,
            scope_baseline_path=None,
            baseline=baseline,
            validation_report=None,
        )
        storage = _make_fake_storage(run)
        controller = MagicMock()
        controller.generate_from_baseline.return_value = fake_result

        with (
            patch("src.config.config.review_storage_backend", "gcp"),
            caplog.at_level(logging.ERROR, logger="src.review_ui.facts"),
            patch("src.storage.cloud_sql_client.persist_approved_run", side_effect=RuntimeError("Cloud SQL down")),
        ):
            refs, res = review_facts.generate_approved_run(
                "run-fail-safe",
                storage=storage,
                controller=controller,
            )

        assert res is fake_result
        assert refs == {}
        storage.update_status.assert_called_once_with("run-fail-safe", "generated", if_state="approved")
        assert "BRG-01 Cloud SQL export failed for run_id=run-fail-safe" in caplog.text
