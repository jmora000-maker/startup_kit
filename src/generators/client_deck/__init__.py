"""Client Kickoff Deck export package (OUT-14)."""

from dataclasses import dataclass, replace
import logging
from pathlib import Path
from typing import Optional, Set

import pptx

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
from src.generators.client_deck.validator import (
    _is_programmatic_contract,
    check_client_deck_traceability,
)
from src.generators.pmo_workbook.rows import WorkbookModel
from src.tools.deck_checks import (
    CLIENT_GOV_LAYOUT_PROFILE,
    check_inv32,
    format_layout_escalation_notes,
)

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


def get_client_deck_target_slides(model: ClientDeckModel) -> Set[int]:
    """Return 1-based writer-populated slide indices for DCK-05 layout checking."""
    chunks_s6 = chunk_workstreams_for_deliverables_table(model.slide6.workstreams)
    total_s6_pages = len(chunks_s6)
    offset = max(0, total_s6_pages - 1)
    targets: Set[int] = {1, 3, 5}
    targets.update(range(6, 6 + total_s6_pages))
    if _is_programmatic_contract(model.contract_type):
        targets.update({8 + offset, 9 + offset})
    targets.update({12 + offset, 15 + offset})
    return targets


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

    # DCK-05: warning-only layout/overflow check scoped to writer-populated slides.
    target_slides = get_client_deck_target_slides(model)
    layout_profile = replace(CLIENT_GOV_LAYOUT_PROFILE, target_slide_indices=target_slides)
    layout_violations = check_inv32(pptx.Presentation(str(saved_path)), profile=layout_profile)
    if layout_violations:
        notes = format_layout_escalation_notes(layout_violations, deck_label="Client Kickoff Deck")
        logger.warning("%s", notes[0])
        model.condensation_escalation_notes.extend(notes)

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
    "get_client_deck_target_slides",
    "ClientDeckResult",
    "ClientDeckModel",
    "TraceRef",
    "ClientDeckTraceManifest",
]
