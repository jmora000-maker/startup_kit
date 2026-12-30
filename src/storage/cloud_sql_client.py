"""Cloud SQL PostgreSQL 16 client and BRG-01 approved-run persistence helpers.

Connects through the Cloud SQL Python Connector using:
- `pg8000` (pure-Python, synchronous — supported by Cloud SQL Python Connector; psycopg2 is not)
- `refresh_strategy="LAZY"` (recommended for Cloud Run where CPU may be throttled between requests)
- `enable_iam_auth=True` with a `cloud_iam_service_account` DB user (no `.gserviceaccount.com` suffix)
- `ip_type=IPTypes.PRIVATE` (Direct VPC egress into the private Cloud SQL VPC)

The Connector always encrypts connections with TLS 1.3 regardless of the instance's `requireSsl` flag.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from google.cloud.sql.connector import Connector, IPTypes
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.config import config
from src.storage.cloud_sql_models import (
    ChangeLogRecord,
    DeckSnapshotRecord,
    ProjectBaselineRecord,
    ScheduleRowPredecessorRecord,
    ScheduleRowRecord,
)

logger = logging.getLogger(__name__)

# Short fail-fast connect timeout (seconds) for both the Cloud SQL Connector
# (default 30s for metadata/API refresh) and pg8000 socket connections (default None).
# Healthy private-VPC IAM connections complete in <1s; 8s allows brief cold-start
# jitter on Cloud Run without hanging the Streamlit UI during an outage or VPC blip.
CLOUD_SQL_CONNECT_TIMEOUT_SECONDS = 8

_connector: Optional[Connector] = None
_engine: Optional[Engine] = None
_session_factory: Optional[sessionmaker[Session]] = None


def resolve_instance_connection_name(
    instance_connection_name: Optional[str] = None,
    project: Optional[str] = None,
    region: Optional[str] = None,
    instance_name: Optional[str] = None,
) -> str:
    """Resolve the Cloud SQL instance connection name (`<project>:<region>:<instance>`)."""
    if instance_connection_name:
        return instance_connection_name.strip()
    if config.cloud_sql_instance_connection_name:
        return config.cloud_sql_instance_connection_name
    proj = (project or config.gcp_project or "toptal-delivery-apps").strip()
    reg = (region or config.cloud_sql_region or "us-east1").strip()
    inst = (instance_name or config.cloud_sql_instance_name or "pg16-private").strip()
    return f"{proj}:{reg}:{inst}"


def resolve_iam_user(user: Optional[str] = None, project: Optional[str] = None) -> str:
    """Resolve the PostgreSQL IAM DB username (without `.gserviceaccount.com` suffix)."""
    if user:
        candidate = user.strip()
    elif config.cloud_sql_iam_user:
        candidate = config.cloud_sql_iam_user
    else:
        proj = (project or config.gcp_project or "toptal-delivery-apps").strip()
        candidate = f"cloudrun-sa@{proj}.iam"
    if candidate.endswith(".gserviceaccount.com"):
        candidate = candidate[: -len(".gserviceaccount.com")]
    return candidate


def _get_connector(timeout: int = CLOUD_SQL_CONNECT_TIMEOUT_SECONDS) -> Connector:
    """Lazily initialize the process-wide Cloud SQL Python Connector."""
    global _connector
    if _connector is None:
        _connector = Connector(refresh_strategy="LAZY", timeout=timeout)
    return _connector


def build_pg8000_creator(
    instance_connection_name: Optional[str] = None,
    user: Optional[str] = None,
    db: Optional[str] = None,
    connector: Optional[Connector] = None,
    connect_timeout: int = CLOUD_SQL_CONNECT_TIMEOUT_SECONDS,
) -> Callable[[], Any]:
    """Return a SQLAlchemy `creator` callable backed by Cloud SQL Python Connector + pg8000."""
    conn_name = resolve_instance_connection_name(instance_connection_name=instance_connection_name)
    iam_user = resolve_iam_user(user=user)
    db_name = (db or config.cloud_sql_db or "startup_kit").strip()

    def _getconn() -> Any:
        active_connector = connector or _get_connector(timeout=connect_timeout)
        return active_connector.connect(
            conn_name,
            "pg8000",
            user=iam_user,
            db=db_name,
            enable_iam_auth=True,
            ip_type=IPTypes.PRIVATE,
            timeout=connect_timeout,
        )

    return _getconn


def get_cloud_sql_engine(
    instance_connection_name: Optional[str] = None,
    user: Optional[str] = None,
    db: Optional[str] = None,
    connector: Optional[Connector] = None,
    pool_size: int = 2,
    max_overflow: int = 3,
    pool_timeout: int = 10,
    connect_timeout: int = CLOUD_SQL_CONNECT_TIMEOUT_SECONDS,
) -> Engine:
    """Create or return the pooled SQLAlchemy engine for Cloud SQL PostgreSQL.

    When explicit connection parameters or a custom connector are supplied, a new
    un-cached Engine is returned (useful for scripts, migrations, and tests).
    """
    global _engine
    is_default = (
        instance_connection_name is None
        and user is None
        and db is None
        and connector is None
    )
    if is_default and _engine is not None:
        return _engine

    engine = create_engine(
        "postgresql+pg8000://",
        creator=build_pg8000_creator(
            instance_connection_name=instance_connection_name,
            user=user,
            db=db,
            connector=connector,
            connect_timeout=connect_timeout,
        ),
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_pre_ping=True,
    )
    if is_default:
        _engine = engine
    return engine


def get_session_factory(engine: Optional[Engine] = None) -> sessionmaker[Session]:
    """Return a SQLAlchemy sessionmaker bound to the Cloud SQL engine."""
    global _session_factory
    if engine is not None:
        return sessionmaker(bind=engine, expire_on_commit=False)
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_cloud_sql_engine(), expire_on_commit=False)
    return _session_factory


def close_cloud_sql_connector() -> None:
    """Dispose the default engine and close the default Cloud SQL Connector."""
    global _connector, _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
        _engine = None
    _session_factory = None
    if _connector is not None:
        _connector.close()
        _connector = None


def _coerce_date(val: Any) -> Optional[date]:
    """Convert date/datetime/ISO date string to `datetime.date`, returning None for blank/non-ISO values."""
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        if "T" in text:
            text = text.split("T", 1)[0]
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    return None


def _coerce_optional_str(val: Any) -> Optional[str]:
    """Convert empty strings to None while preserving non-empty strings."""
    if val is None:
        return None
    text = str(val).strip()
    return text if text else None


def _to_json_dict(obj: Any) -> Optional[Dict[str, Any]]:
    """Serialize a Pydantic model, dict, or dataclass to a JSON-safe dict."""
    if obj is None:
        return None
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if isinstance(obj, dict):
        return obj
    return None


def parse_predecessors(predecessor: Optional[str]) -> List[Tuple[str, int]]:
    """Parse a comma-separated `ScheduleRow.predecessor` string into ordered unique `(ref, position)` pairs."""
    if not predecessor:
        return []
    seen: set[str] = set()
    parsed: List[Tuple[str, int]] = []
    pos = 0
    for token in str(predecessor).split(","):
        ref = token.strip()
        if not ref or ref in seen:
            continue
        seen.add(ref)
        parsed.append((ref, pos))
        pos += 1
    return parsed


def build_workbook_summary(wb_result: Any, wb_model: Any) -> Optional[Dict[str, Any]]:
    """Extract summary counts and flags from `PMOWorkbookResult` / `WorkbookModel`."""
    if wb_result is None and wb_model is None:
        return None
    summary: Dict[str, Any] = {}
    if wb_result is not None:
        for attr in (
            "schedule_rows",
            "wbs_rows",
            "task_rows",
            "raid_rows",
            "unmapped_deliverables",
            "workstreams_count",
            "milestones_count",
            "checkpoints_count",
            "excluded_items",
            "evidence_flags",
        ):
            if hasattr(wb_result, attr):
                summary[attr] = getattr(wb_result, attr)
    if wb_model is not None:
        if hasattr(wb_model, "has_synthetic_sow_references"):
            summary["has_synthetic_sow_references"] = wb_model.has_synthetic_sow_references
        if hasattr(wb_model, "timeline_truncated"):
            summary["timeline_truncated"] = wb_model.timeline_truncated
        if hasattr(wb_model, "evidence_flags"):
            summary["evidence_flag_messages"] = list(wb_model.evidence_flags or [])
        if hasattr(wb_model, "flagged_evidence_deliverables"):
            summary["flagged_evidence_deliverables"] = sorted(
                wb_model.flagged_evidence_deliverables or []
            )
    return summary


def _find_artifact_ref(references: Dict[str, str], file_path: Any) -> Optional[str]:
    """Look up a stored artifact reference by exact filename match in `references`."""
    if not references or file_path is None:
        return None
    name = Path(file_path).name
    if name in references:
        return references[name]
    for key, ref in references.items():
        if key.endswith(name) or str(ref).endswith(name):
            return ref
    return None


def serialize_deck_model(deck_model: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Split a deck model dataclass into `(model_payload_without_manifest, trace_manifest_dict)`."""
    if dataclasses.is_dataclass(deck_model) and not isinstance(deck_model, type):
        payload = dataclasses.asdict(deck_model)
    elif hasattr(deck_model, "model_dump"):
        payload = deck_model.model_dump(mode="json")
    elif isinstance(deck_model, dict):
        payload = dict(deck_model)
    else:
        payload = {}

    payload.pop("manifest", None)

    manifest = getattr(deck_model, "manifest", None)
    if manifest is not None and hasattr(manifest, "to_dict"):
        trace_manifest = manifest.to_dict()
    elif isinstance(manifest, dict):
        trace_manifest = manifest
    else:
        trace_manifest = {"project_name": getattr(deck_model, "project_name", ""), "entries_count": 0, "entries": []}
    return payload, trace_manifest


def _first_present(*values: Any) -> Optional[str]:
    for v in values:
        cleaned = _coerce_optional_str(v)
        if cleaned is not None:
            return cleaned
    return None


def persist_approved_run_to_session(
    session: Session,
    *,
    run_id: str,
    run: Any,
    baseline: Any,
    result: Any,
    references: Optional[Dict[str, str]] = None,
    start_date: Optional[date] = None,
) -> Dict[str, Any]:
    """Write all BRG-01 records for an approved generated run inside an active SQLAlchemy Session."""
    refs = dict(references or {})
    effective_baseline = getattr(result, "baseline", None) or baseline
    wb_result = getattr(result, "workbook", None)
    wb_model = getattr(wb_result, "model", None) if wb_result is not None else None
    gov_context = getattr(effective_baseline, "governance_context", None)
    charter = getattr(effective_baseline, "charter", None)
    gate_decision = getattr(effective_baseline, "gate_decision", None)

    validation_obj = getattr(result, "validation_report", None) or getattr(
        effective_baseline, "validation_report", None
    )
    validation_dict = _to_json_dict(validation_obj)
    if validation_dict is None and run is not None:
        raw_val = getattr(run, "validation_report", None)
        if isinstance(raw_val, dict):
            validation_dict = raw_val

    baseline_record = ProjectBaselineRecord(
        run_id=run_id,
        project_name=getattr(effective_baseline, "project_name", "") or getattr(run, "project_name", ""),
        client_name=_first_present(
            getattr(gov_context, "client_name", None),
            getattr(charter, "client_name", None),
            getattr(wb_model, "client_name", None),
        ),
        governance_tier=str(getattr(effective_baseline, "governance_tier", "Partnered")),
        contract_type=str(getattr(effective_baseline, "contract_type", "Time and Materials")),
        workflow_state=str(getattr(effective_baseline, "workflow_state", "Ready for G-01 Gate Review")),
        delivery_manager=_first_present(
            getattr(gov_context, "delivery_manager", None),
            getattr(charter, "delivery_manager", None),
            getattr(wb_model, "delivery_manager", None),
        ),
        talent_pm=_first_present(
            getattr(gov_context, "talent_pm", None),
            getattr(charter, "talent_pm", None),
            getattr(wb_model, "talent_pm", None),
        ),
        pmo_lead=_first_present(
            getattr(gov_context, "pmo_lead", None),
            getattr(charter, "pmo_lead", None),
        ),
        author_name=_coerce_optional_str(getattr(effective_baseline, "author_name", None)),
        approver_name=_coerce_optional_str(getattr(effective_baseline, "approver_name", None)),
        concurring_approver_name=_coerce_optional_str(
            getattr(effective_baseline, "concurring_approver_name", None)
        ),
        readiness_score=Decimal(str(round(float(getattr(effective_baseline, "readiness_score", 0.0) or 0.0), 2))),
        sla_met=bool(getattr(effective_baseline, "sla_met", False)),
        segregation_of_duties_verified=bool(
            getattr(effective_baseline, "segregation_of_duties_verified", False)
        ),
        start_date=_coerce_date(getattr(wb_model, "start_date", None)) or _coerce_date(start_date),
        start_date_basis=_coerce_optional_str(getattr(wb_model, "start_date_basis", None)),
        sow_awarded_date=_coerce_date(getattr(effective_baseline, "sow_awarded_date", None)),
        original_sow_start_date=_coerce_date(getattr(effective_baseline, "original_sow_start_date", None)),
        kit_drafted_date=_coerce_date(getattr(effective_baseline, "kit_drafted_date", None)),
        generation_date=_coerce_date(getattr(wb_model, "generation_date", None)),
        gate_decision_status=_coerce_optional_str(
            getattr(gate_decision, "gate_decision_status", None)
        ),
        gate_approval_date=_coerce_date(getattr(gate_decision, "approval_date", None)),
        outputs_selected=getattr(run, "outputs", None) if run is not None else None,
        artifact_refs=refs,
        readiness_breakdown=dict(getattr(effective_baseline, "readiness_breakdown", None) or {}),
        workbook_summary=build_workbook_summary(wb_result, wb_model),
        baseline_payload=_to_json_dict(effective_baseline) or {},
        validation_report=validation_dict,
        source_run_created_at=getattr(run, "created_at", None) if run is not None else None,
    )
    session.merge(baseline_record)

    schedule_rows_written = 0
    predecessors_written = 0
    if wb_model is not None and getattr(wb_model, "schedule_rows", None):
        for idx, row in enumerate(wb_model.schedule_rows):
            row_record = ScheduleRowRecord(
                run_id=run_id,
                wbs_code=str(row.wbs_code),
                row_order=idx,
                row_type=str(row.row_type),
                workstream=str(row.workstream),
                milestone_id=_coerce_optional_str(row.milestone_id),
                name=str(row.name),
                scope=_coerce_optional_str(row.scope),
                owner=_coerce_optional_str(row.owner),
                planned_start=_coerce_date(row.planned_start),
                planned_finish=_coerce_date(row.planned_finish),
                internal_buffer_date=_coerce_date(row.internal_buffer_date),
                external_date=_coerce_date(row.external_date),
                date_basis=_coerce_optional_str(row.date_basis),
                status=_coerce_optional_str(row.status),
                client_prerequisites=_coerce_optional_str(row.client_prerequisites),
                critical_path_assumptions=_coerce_optional_str(row.critical_path_assumptions),
                linked_deliverables=_coerce_optional_str(row.linked_deliverables),
                sow_references=_coerce_optional_str(row.sow_stories),
                linked_raid_ids=_coerce_optional_str(row.linked_raid_ids),
                source=_coerce_optional_str(row.source),
                notes=_coerce_optional_str(row.notes),
                outline_level=int(getattr(row, "outline_level", 0) or 0),
            )
            session.merge(row_record)
            schedule_rows_written += 1

            for pred_ref, pos in parse_predecessors(getattr(row, "predecessor", None)):
                session.merge(
                    ScheduleRowPredecessorRecord(
                        run_id=run_id,
                        wbs_code=str(row.wbs_code),
                        predecessor_ref=pred_ref,
                        position=pos,
                    )
                )
                predecessors_written += 1

    decks_written: List[str] = []
    gov_deck_result = getattr(result, "governance_deck", None) or getattr(result, "slides", None)
    client_deck_result = getattr(result, "client_deck", None)

    for deck_kind, deck_result in (("governance", gov_deck_result), ("client", client_deck_result)):
        if deck_result is None:
            continue
        deck_model = getattr(deck_result, "model", None)
        if deck_model is None:
            continue
        model_payload, trace_manifest = serialize_deck_model(deck_model)
        session.add(
            DeckSnapshotRecord(
                run_id=run_id,
                deck_kind=deck_kind,
                project_name=str(
                    getattr(deck_model, "project_name", None) or baseline_record.project_name
                ),
                contract_type=_coerce_optional_str(getattr(deck_model, "contract_type", None)),
                slides_count=int(getattr(deck_result, "slides_count", 0) or 0),
                trace_entries_count=int(
                    getattr(deck_result, "trace_entries_count", None)
                    or len(trace_manifest.get("entries", []))
                ),
                artifact_ref=_find_artifact_ref(refs, getattr(deck_result, "file_path", None)),
                manifest_ref=_find_artifact_ref(refs, getattr(deck_result, "manifest_path", None)),
                model_payload=model_payload,
                trace_manifest=trace_manifest,
            )
        )
        decks_written.append(deck_kind)

    session.add(
        ChangeLogRecord(
            run_id=run_id,
            entity_type="baseline",
            entity_key=run_id,
            action="created",
            actor=baseline_record.approver_name,
            source_system="startup_kit",
            changed_fields={
                "used_result_baseline": getattr(result, "baseline", None) is not None,
                "schedule_rows_count": schedule_rows_written,
                "predecessors_count": predecessors_written,
                "decks_written": decks_written,
                "artifact_count": len(refs),
            },
        )
    )

    return {
        "run_id": run_id,
        "used_result_baseline": getattr(result, "baseline", None) is not None,
        "schedule_rows_written": schedule_rows_written,
        "predecessors_written": predecessors_written,
        "decks_written": decks_written,
    }


def persist_approved_run(
    *,
    run_id: str,
    run: Any,
    baseline: Any,
    result: Any,
    references: Optional[Dict[str, str]] = None,
    start_date: Optional[date] = None,
    session_factory: Optional[sessionmaker[Session]] = None,
) -> Dict[str, Any]:
    """Persist an approved generated run to Cloud SQL in a single transaction."""
    factory = session_factory or get_session_factory()
    with factory() as session:
        with session.begin():
            return persist_approved_run_to_session(
                session,
                run_id=run_id,
                run=run,
                baseline=baseline,
                result=result,
                references=references,
                start_date=start_date,
            )
