"""SQLAlchemy ORM models for the BRG-01 Cloud SQL (PostgreSQL 16) export schema.

Column and table names intentionally avoid Startup-Kit-specific prefixes so a future
Governance Platform migration onto a shared Cloud SQL instance can reuse them directly.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    Numeric,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


# Use PostgreSQL JSONB on Postgres while staying inspectable on non-Postgres dialects (e.g. SQLite tests).
JSONB_TYPE = JSONB().with_variant(JSON(), "sqlite")


class Base(DeclarativeBase):
    """Declarative base for all BRG-01 Cloud SQL tables."""


class ProjectBaselineRecord(Base):
    """Approved project baseline snapshot, keyed by run_id."""

    __tablename__ = "project_baselines"

    run_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    project_name: Mapped[str] = mapped_column(Text, nullable=False)
    client_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    governance_tier: Mapped[str] = mapped_column(Text, nullable=False)
    contract_type: Mapped[str] = mapped_column(Text, nullable=False)
    workflow_state: Mapped[str] = mapped_column(Text, nullable=False)
    delivery_manager: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    talent_pm: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pmo_lead: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    author_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    approver_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    concurring_approver_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    readiness_score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    sla_met: Mapped[bool] = mapped_column(Boolean, nullable=False)
    segregation_of_duties_verified: Mapped[bool] = mapped_column(Boolean, nullable=False)
    start_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    start_date_basis: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sow_awarded_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    original_sow_start_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    kit_drafted_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    generation_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    gate_decision_status: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gate_approval_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    outputs_selected: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB_TYPE, nullable=True)
    artifact_refs: Mapped[Dict[str, Any]] = mapped_column(
        JSONB_TYPE, nullable=False, server_default=text("'{}'::jsonb")
    )
    readiness_breakdown: Mapped[Dict[str, Any]] = mapped_column(
        JSONB_TYPE, nullable=False, server_default=text("'{}'::jsonb")
    )
    workbook_summary: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB_TYPE, nullable=True)
    baseline_payload: Mapped[Dict[str, Any]] = mapped_column(JSONB_TYPE, nullable=False)
    validation_report: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB_TYPE, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    source_run_created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    schedule_rows: Mapped[List["ScheduleRowRecord"]] = relationship(
        back_populates="baseline", cascade="all, delete-orphan"
    )
    deck_snapshots: Mapped[List["DeckSnapshotRecord"]] = relationship(
        back_populates="baseline", cascade="all, delete-orphan"
    )
    change_logs: Mapped[List["ChangeLogRecord"]] = relationship(
        back_populates="baseline", cascade="all, delete-orphan"
    )


class ScheduleRowRecord(Base):
    """Normalized PMO workbook schedule row, keyed by (run_id, wbs_code).

    Note: Excel-only `child_row_range` is intentionally omitted.
    """

    __tablename__ = "schedule_rows"
    __table_args__ = (
        CheckConstraint(
            "row_type IN ('Workstream', 'Milestone', 'Checkpoint', 'Recurring')",
            name="ck_schedule_rows_row_type",
        ),
        Index("ix_schedule_rows_run_id_row_type", "run_id", "row_type"),
        Index("ix_schedule_rows_run_id_milestone_id", "run_id", "milestone_id"),
    )

    run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("project_baselines.run_id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    wbs_code: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    row_order: Mapped[int] = mapped_column(Integer, nullable=False)
    row_type: Mapped[str] = mapped_column(Text, nullable=False)
    workstream: Mapped[str] = mapped_column(Text, nullable=False)
    milestone_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    owner: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    planned_start: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    planned_finish: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    internal_buffer_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    external_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    date_basis: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    client_prerequisites: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    critical_path_assumptions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    linked_deliverables: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sow_references: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    linked_raid_ids: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    outline_level: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    baseline: Mapped["ProjectBaselineRecord"] = relationship(back_populates="schedule_rows")
    predecessors: Mapped[List["ScheduleRowPredecessorRecord"]] = relationship(
        back_populates="schedule_row", cascade="all, delete-orphan"
    )


class ScheduleRowPredecessorRecord(Base):
    """Join table for comma-separated predecessor references on a schedule row."""

    __tablename__ = "schedule_row_predecessors"
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "wbs_code"],
            ["schedule_rows.run_id", "schedule_rows.wbs_code"],
            ondelete="CASCADE",
            name="fk_schedule_row_predecessors_schedule_row",
        ),
    )

    run_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    wbs_code: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    predecessor_ref: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    position: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    schedule_row: Mapped["ScheduleRowRecord"] = relationship(back_populates="predecessors")


class DeckSnapshotRecord(Base):
    """Snapshot of a generated governance or client deck model plus its trace manifest."""

    __tablename__ = "deck_snapshots"
    __table_args__ = (
        UniqueConstraint("run_id", "deck_kind", name="uq_deck_snapshots_run_id_deck_kind"),
        CheckConstraint(
            "deck_kind IN ('governance', 'client')",
            name="ck_deck_snapshots_deck_kind",
        ),
    )

    snapshot_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True, nullable=False
    )
    run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("project_baselines.run_id", ondelete="CASCADE"),
        nullable=False,
    )
    deck_kind: Mapped[str] = mapped_column(Text, nullable=False)
    project_name: Mapped[str] = mapped_column(Text, nullable=False)
    contract_type: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    slides_count: Mapped[int] = mapped_column(Integer, nullable=False)
    trace_entries_count: Mapped[int] = mapped_column(Integer, nullable=False)
    artifact_ref: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    manifest_ref: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    model_payload: Mapped[Dict[str, Any]] = mapped_column(JSONB_TYPE, nullable=False)
    trace_manifest: Mapped[Dict[str, Any]] = mapped_column(JSONB_TYPE, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    baseline: Mapped["ProjectBaselineRecord"] = relationship(back_populates="deck_snapshots")


class ChangeLogRecord(Base):
    """Append-only audit log for baseline, schedule, and deck persistence events."""

    __tablename__ = "change_log"
    __table_args__ = (
        Index("ix_change_log_run_id_created_at_desc", "run_id", text("created_at DESC")),
        Index("ix_change_log_entity_type_entity_key", "entity_type", "entity_key"),
    )

    change_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True, nullable=False
    )
    run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("project_baselines.run_id", ondelete="CASCADE"),
        nullable=False,
    )
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_system: Mapped[str] = mapped_column(Text, nullable=False)
    changed_fields: Mapped[Dict[str, Any]] = mapped_column(
        JSONB_TYPE, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    baseline: Mapped["ProjectBaselineRecord"] = relationship(back_populates="change_logs")
