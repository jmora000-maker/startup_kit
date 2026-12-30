"""Initial BRG-01 schema for Cloud SQL PostgreSQL 16.

Revision ID: 0001_initial_brg01_schema
Revises:
Create Date: 2026-12-30

One-time post-migration GRANT statements (run manually once as a privileged DB user;
the Cloud SQL IAM service account user has only PUBLIC access by default):

    GRANT USAGE ON SCHEMA public TO "cloudrun-sa@toptal-delivery-apps.iam";
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "cloudrun-sa@toptal-delivery-apps.iam";
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "cloudrun-sa@toptal-delivery-apps.iam";
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "cloudrun-sa@toptal-delivery-apps.iam";
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "cloudrun-sa@toptal-delivery-apps.iam";
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0001_initial_brg01_schema"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSONB_TYPE = postgresql.JSONB().with_variant(sa.JSON(), "sqlite")


def upgrade() -> None:
    """Create the five BRG-01 tables and their constraints/indexes."""
    op.create_table(
        "project_baselines",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("project_name", sa.Text(), nullable=False),
        sa.Column("client_name", sa.Text(), nullable=True),
        sa.Column("governance_tier", sa.Text(), nullable=False),
        sa.Column("contract_type", sa.Text(), nullable=False),
        sa.Column("workflow_state", sa.Text(), nullable=False),
        sa.Column("delivery_manager", sa.Text(), nullable=True),
        sa.Column("talent_pm", sa.Text(), nullable=True),
        sa.Column("pmo_lead", sa.Text(), nullable=True),
        sa.Column("author_name", sa.Text(), nullable=True),
        sa.Column("approver_name", sa.Text(), nullable=True),
        sa.Column("concurring_approver_name", sa.Text(), nullable=True),
        sa.Column("readiness_score", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("sla_met", sa.Boolean(), nullable=False),
        sa.Column("segregation_of_duties_verified", sa.Boolean(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("start_date_basis", sa.Text(), nullable=True),
        sa.Column("sow_awarded_date", sa.Date(), nullable=True),
        sa.Column("original_sow_start_date", sa.Date(), nullable=True),
        sa.Column("kit_drafted_date", sa.Date(), nullable=True),
        sa.Column("generation_date", sa.Date(), nullable=True),
        sa.Column("gate_decision_status", sa.Text(), nullable=True),
        sa.Column("gate_approval_date", sa.Date(), nullable=True),
        sa.Column("outputs_selected", JSONB_TYPE, nullable=True),
        sa.Column("artifact_refs", JSONB_TYPE, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("readiness_breakdown", JSONB_TYPE, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("workbook_summary", JSONB_TYPE, nullable=True),
        sa.Column("baseline_payload", JSONB_TYPE, nullable=False),
        sa.Column("validation_report", JSONB_TYPE, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("source_run_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("run_id"),
    )

    op.create_table(
        "schedule_rows",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("wbs_code", sa.Text(), nullable=False),
        sa.Column("row_order", sa.Integer(), nullable=False),
        sa.Column("row_type", sa.Text(), nullable=False),
        sa.Column("workstream", sa.Text(), nullable=False),
        sa.Column("milestone_id", sa.Text(), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=True),
        sa.Column("owner", sa.Text(), nullable=True),
        sa.Column("planned_start", sa.Date(), nullable=True),
        sa.Column("planned_finish", sa.Date(), nullable=True),
        sa.Column("internal_buffer_date", sa.Date(), nullable=True),
        sa.Column("external_date", sa.Date(), nullable=True),
        sa.Column("date_basis", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=True),
        sa.Column("client_prerequisites", sa.Text(), nullable=True),
        sa.Column("critical_path_assumptions", sa.Text(), nullable=True),
        sa.Column("linked_deliverables", sa.Text(), nullable=True),
        sa.Column("sow_references", sa.Text(), nullable=True),
        sa.Column("linked_raid_ids", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("outline_level", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.CheckConstraint(
            "row_type IN ('Workstream', 'Milestone', 'Checkpoint', 'Recurring')",
            name="ck_schedule_rows_row_type",
        ),
        sa.ForeignKeyConstraint(["run_id"], ["project_baselines.run_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id", "wbs_code"),
    )
    op.create_index("ix_schedule_rows_run_id_row_type", "schedule_rows", ["run_id", "row_type"], unique=False)
    op.create_index(
        "ix_schedule_rows_run_id_milestone_id", "schedule_rows", ["run_id", "milestone_id"], unique=False
    )

    op.create_table(
        "schedule_row_predecessors",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("wbs_code", sa.Text(), nullable=False),
        sa.Column("predecessor_ref", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.ForeignKeyConstraint(
            ["run_id", "wbs_code"],
            ["schedule_rows.run_id", "schedule_rows.wbs_code"],
            name="fk_schedule_row_predecessors_schedule_row",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("run_id", "wbs_code", "predecessor_ref"),
    )

    op.create_table(
        "deck_snapshots",
        sa.Column("snapshot_id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("deck_kind", sa.Text(), nullable=False),
        sa.Column("project_name", sa.Text(), nullable=False),
        sa.Column("contract_type", sa.Text(), nullable=True),
        sa.Column("slides_count", sa.Integer(), nullable=False),
        sa.Column("trace_entries_count", sa.Integer(), nullable=False),
        sa.Column("artifact_ref", sa.Text(), nullable=True),
        sa.Column("manifest_ref", sa.Text(), nullable=True),
        sa.Column("model_payload", JSONB_TYPE, nullable=False),
        sa.Column("trace_manifest", JSONB_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("deck_kind IN ('governance', 'client')", name="ck_deck_snapshots_deck_kind"),
        sa.ForeignKeyConstraint(["run_id"], ["project_baselines.run_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("snapshot_id"),
        sa.UniqueConstraint("run_id", "deck_kind", name="uq_deck_snapshots_run_id_deck_kind"),
    )

    op.create_table(
        "change_log",
        sa.Column("change_id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("entity_key", sa.Text(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=True),
        sa.Column("source_system", sa.Text(), nullable=False),
        sa.Column("changed_fields", JSONB_TYPE, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["project_baselines.run_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("change_id"),
    )
    op.create_index(
        "ix_change_log_run_id_created_at_desc",
        "change_log",
        ["run_id", sa.text("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_change_log_entity_type_entity_key",
        "change_log",
        ["entity_type", "entity_key"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the five BRG-01 tables in reverse dependency order."""
    op.drop_index("ix_change_log_entity_type_entity_key", table_name="change_log")
    op.drop_index("ix_change_log_run_id_created_at_desc", table_name="change_log")
    op.drop_table("change_log")

    op.drop_table("deck_snapshots")

    op.drop_table("schedule_row_predecessors")

    op.drop_index("ix_schedule_rows_run_id_milestone_id", table_name="schedule_rows")
    op.drop_index("ix_schedule_rows_run_id_row_type", table_name="schedule_rows")
    op.drop_table("schedule_rows")

    op.drop_table("project_baselines")
