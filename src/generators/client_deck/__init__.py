"""Client Kickoff Deck export package (OUT-14)."""

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Optional

from src.core.interfaces import ILLMClient
from src.core.models import StartupKitBaseline
from src.generators.formatting import sanitize_filename
from src.generators.client_deck.builder import build_client_deck_model
from src.generators.client_deck.spec import ClientDeckModel
from src.generators.client_deck.trace import ClientDeckTraceManifest, TraceRef
from src.generators.client_deck.writer import (
    chunk_workstreams_for_deliverables_table,
    write_client_deck,
)
from src.generators.client_deck.validator import check_client_deck_traceability
from src.generators.pmo_workbook.rows import WorkbookModel

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClientDeckResult:
    """Result summary of Client Kickoff Deck generation."""
    file_path: Path
    manifest_path: Path
    slides_count: int
    trace_entries_count: int
    project_name: str
    model: Optional[ClientDeckModel] = None


def export_client_deck(
    baseline: StartupKitBaseline,
    output_dir: Path,
    template_path: Optional[Path] = None,
    llm_client: Optional[ILLMClient] = None,
    wb: Optional[WorkbookModel] = None,
) -> ClientDeckResult:
    """Build and save {Project_Name}_Client_Kickoff_Deck.pptx and trace manifest into output_dir (OUT-14 / HTL-100)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    clean_name = sanitize_filename(baseline.project_name)
    target_path = output_dir / f"{clean_name}_Client_Kickoff_Deck.pptx"

    model = build_client_deck_model(baseline, llm_client=llm_client, wb=wb)
    saved_path = write_client_deck(model, target_path, template_path=template_path)
    manifest_path = target_path.with_name(f"{clean_name}_Client_Kickoff_Deck.trace.json")

    is_programmatic = bool(baseline.contract_type and any(k in baseline.contract_type.strip().lower() for k in ("programmatic", "retainer")))
    if is_programmatic:
        logger.debug(
            "Skipping Project-template Client Kickoff Deck traceability validator for Programmatic contract '%s'.",
            baseline.project_name,
        )
    else:
        findings = check_client_deck_traceability(
            baseline,
            saved_path,
            manifest_path=manifest_path,
            template_path=template_path,
        )
        if findings:
            if saved_path.exists():
                saved_path.unlink()
            details = "; ".join(f"{f.invariant_id}: {f.message}" for f in findings)
            raise ValueError(f"Client Kickoff Deck traceability validation failed: {details}")

    chunks_s6 = chunk_workstreams_for_deliverables_table(model.slide6.workstreams)
    total_slides = 15 + len(chunks_s6)

    return ClientDeckResult(
        file_path=saved_path,
        manifest_path=manifest_path,
        slides_count=total_slides,
        trace_entries_count=len(model.manifest.entries),
        project_name=baseline.project_name,
        model=model,
    )


__all__ = [
    "export_client_deck",
    "build_client_deck_model",
    "write_client_deck",
    "check_client_deck_traceability",
    "ClientDeckResult",
    "ClientDeckModel",
    "TraceRef",
    "ClientDeckTraceManifest",
]
