"""PS Governance Kickoff Deck export package (HTL-72)."""

from dataclasses import dataclass, replace
import logging
from pathlib import Path
from typing import Optional, Set

import pptx

from src.core.interfaces import ILLMClient
from src.core.models import StartupKitBaseline
from src.generators.formatting import sanitize_filename
from src.generators.client_deck.spec import (
    Slide5Model as ClientSlide5Model,
    Slide6Model as ClientSlide6Model,
)
from src.generators.client_deck.validator import _is_programmatic_contract
from src.generators.client_deck.writer import chunk_workstreams_for_deliverables_table
from src.generators.governance_deck.builder import build_governance_deck_model
from src.generators.governance_deck.spec import GovernanceDeckModel
from src.generators.governance_deck.trace import GovernanceDeckTraceManifest, TraceRef
from src.generators.governance_deck.writer import write_governance_deck
from src.generators.governance_deck.validator import check_governance_deck_traceability
from src.generators.pmo_workbook.rows import WorkbookModel
from src.tools.deck_checks import (
    CLIENT_GOV_LAYOUT_PROFILE,
    check_inv32,
    format_layout_escalation_notes,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GovernanceDeckResult:
    """Result summary of PS Governance Kickoff Deck generation."""
    file_path: Path
    manifest_path: Path
    slides_count: int
    trace_entries_count: int
    project_name: str
    model: Optional[GovernanceDeckModel] = None


def get_governance_deck_target_slides(model: GovernanceDeckModel) -> Set[int]:
    """Return 1-based writer-populated slide indices for DCK-05 layout checking."""
    chunks_s14 = chunk_workstreams_for_deliverables_table(model.slide14.workstreams)
    total_s14_pages = len(chunks_s14)
    if _is_programmatic_contract(model.contract_type):
        targets: Set[int] = {1, 2, 8, 9, 12, 13, 14}
        targets.update(range(15, 15 + total_s14_pages))
        offset = 14 + total_s14_pages
        targets.update({offset + 5, offset + 6})  # Risk Register, Next Steps (1-based)
        return targets

    rows_s15 = model.slide15.rows
    max_per_page = len(rows_s15) if len(rows_s15) <= 7 else 4
    chunks_s15 = [rows_s15[i : i + max_per_page] for i in range(0, len(rows_s15), max_per_page)] if rows_s15 else [[]]
    total_s15_pages = len(chunks_s15)
    targets = {1, 11, 13, 14}
    targets.update(range(15, 15 + total_s14_pages))
    ac_start = 15 + total_s14_pages
    targets.update(range(ac_start, ac_start + total_s15_pages))
    after_ac = ac_start + total_s15_pages
    targets.update({after_ac, after_ac + 1, after_ac + 2, after_ac + 3})
    return targets


def export_governance_deck(
    baseline: StartupKitBaseline,
    output_dir: Path,
    template_path: Optional[Path] = None,
    client_template_path: Optional[Path] = None,
    wb: Optional[WorkbookModel] = None,
    llm_client: Optional[ILLMClient] = None,
    client_slide5: Optional[ClientSlide5Model] = None,
    client_slide6: Optional[ClientSlide6Model] = None,
) -> GovernanceDeckResult:
    """Build and save {Project_Name}_PS_Governance_Kickoff.pptx and trace manifest into output_dir (HTL-72 / HTL-100)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    clean_name = sanitize_filename(baseline.project_name)
    target_path = output_dir / f"{clean_name}_PS_Governance_Kickoff.pptx"

    model = build_governance_deck_model(
        baseline,
        wb=wb,
        llm_client=llm_client,
        client_slide5=client_slide5,
        client_slide6=client_slide6,
    )
    saved_path = write_governance_deck(
        model,
        target_path,
        template_path=template_path,
        client_template_path=client_template_path,
    )
    manifest_path = target_path.with_name(f"{clean_name}_PS_Governance_Kickoff.trace.json")

    validation_errors = check_governance_deck_traceability(
        model,
        saved_path,
        baseline=baseline,
        wb=wb,
    )
    if validation_errors:
        if saved_path.exists():
            saved_path.unlink()
        details = "; ".join(validation_errors)
        raise ValueError(f"PS Governance Kickoff Deck traceability validation failed: {details}")

    # DCK-05: warning-only layout/overflow check scoped to writer-populated slides.
    target_slides = get_governance_deck_target_slides(model)
    layout_profile = replace(CLIENT_GOV_LAYOUT_PROFILE, target_slide_indices=target_slides)
    layout_violations = check_inv32(pptx.Presentation(str(saved_path)), profile=layout_profile)
    if layout_violations:
        notes = format_layout_escalation_notes(
            layout_violations,
            deck_label="PS Governance Kickoff Deck",
        )
        logger.warning("%s", notes[0])
        model.condensation_escalation_notes.extend(notes)

    chunks_s14 = chunk_workstreams_for_deliverables_table(model.slide14.workstreams)
    total_s14_pages = len(chunks_s14)
    is_programmatic = bool(baseline.contract_type and any(k in baseline.contract_type.strip().lower() for k in ("programmatic", "retainer")))
    if is_programmatic:
        total_slides = 21 + total_s14_pages
    else:
        rows_s15 = model.slide15.rows
        max_per_page = len(rows_s15) if len(rows_s15) <= 7 else 4
        chunks_s15 = [rows_s15[i : i + max_per_page] for i in range(0, len(rows_s15), max_per_page)] if rows_s15 else [[]]
        total_s15_pages = len(chunks_s15)
        total_slides = 18 + total_s14_pages + total_s15_pages

    return GovernanceDeckResult(
        file_path=saved_path,
        manifest_path=manifest_path,
        slides_count=total_slides,
        trace_entries_count=len(model.manifest.entries),
        project_name=baseline.project_name,
        model=model,
    )


__all__ = [
    "export_governance_deck",
    "build_governance_deck_model",
    "write_governance_deck",
    "check_governance_deck_traceability",
    "get_governance_deck_target_slides",
    "GovernanceDeckResult",
    "GovernanceDeckModel",
    "TraceRef",
    "GovernanceDeckTraceManifest",
]
