"""Validation and structural checks for PS Governance Kickoff Deck (HTL-72)."""

from pathlib import Path
from typing import Dict, List, Optional
import pptx

from src.core.models import StartupKitBaseline
from src.generators.client_deck.validator import (
    _extract_slide_text,
    _is_programmatic_contract,
    _slide_text_blob,
)
from src.generators.deck_content_trace import (
    check_deliverables_ids_and_names,
    check_governance_acceptance_criteria_table,
    check_programmatic_overview_stakeholders,
    check_risk_register_content,
    validate_manifest_entries,
)
from src.generators.deck_numeric_facts import extract_deck_numeric_facts
from src.generators.governance_deck.spec import GovernanceDeckModel
from src.generators.pmo_workbook.rows import WorkbookModel

_PROGRAMMATIC_PILL_NUMBERS = {"01", "02", "03", "04", "05", "06", "07", "08"}


def _check_slide1_cover(prs: pptx.Presentation, is_programmatic: bool, errors: List[str]) -> None:
    if len(prs.slides) < 1:
        return
    s1_text = " ".join([s.text_frame.text for s in prs.slides[0].shapes if s.has_text_frame])
    if "Governance Kickoff" not in s1_text:
        errors.append("Slide 1 title is missing 'Governance Kickoff'")
    if not is_programmatic and "Aligning on governance, outcomes and project plan." not in s1_text:
        errors.append("Slide 1 is missing subtitle 'Aligning on governance, outcomes and project plan.'")
    if is_programmatic:
        if "[Client Name]" in s1_text or "[Project Name]" in s1_text or "[Engagement Name]" in s1_text:
            errors.append("Slide 1 contains unreplaced [Client Name], [Project Name], or [Engagement Name] placeholders")
    else:
        if "[Client Name]" in s1_text or "[Project Name]" in s1_text:
            errors.append("Slide 1 contains unreplaced [Client Name] or [Project Name] placeholders")


def _check_change_decision_matrix(prs: pptx.Presentation, slide_idx: int, errors: List[str]) -> None:
    if len(prs.slides) <= slide_idx:
        return
    slide_num = slide_idx + 1
    text = " ".join([s.text_frame.text for s in prs.slides[slide_idx].shapes if s.has_text_frame])
    if "Change Decision Matrix" not in text:
        errors.append(f"Slide {slide_num} title is missing 'Change Decision Matrix'")
    if "DECISION RIGHTS IN PRACTICE" not in text:
        errors.append(f"Slide {slide_num} kicker is missing 'DECISION RIGHTS IN PRACTICE'")


def _check_deliverables_pages(prs: pptx.Presentation, start_idx: int, count: int, errors: List[str]) -> None:
    for p_idx in range(count):
        slide_idx = start_idx + p_idx
        if len(prs.slides) <= slide_idx:
            continue
        text = " ".join([s.text_frame.text for s in prs.slides[slide_idx].shapes if s.has_text_frame])
        if "[high level summary" in text or "[Workstream or Feature" in text:
            errors.append(f"Slide {slide_idx + 1} contains unreplaced placeholder text")


def _check_table_present(prs: pptx.Presentation, slide_idx: int, label: str, errors: List[str]) -> None:
    if len(prs.slides) <= slide_idx:
        return
    if not any(s.has_table for s in prs.slides[slide_idx].shapes):
        errors.append(f"Slide {slide_idx + 1} is missing {label} table")


def _check_manifest(
    pptx_path: Path,
    model: GovernanceDeckModel,
    errors: List[str],
    *,
    prs: Optional[pptx.Presentation] = None,
    slide_map: Optional[Dict[int, List[int]]] = None,
    baseline: Optional[StartupKitBaseline] = None,
    wb: Optional[WorkbookModel] = None,
) -> None:
    manifest_path = pptx_path.with_name(f"{pptx_path.stem}.trace.json")
    if not manifest_path.exists():
        errors.append(f"Trace manifest file missing at {manifest_path}")
    elif len(model.manifest.entries) == 0:
        errors.append("Trace manifest has 0 entries")
    elif prs is not None and slide_map is not None and baseline is not None:
        errors.extend(validate_manifest_entries(manifest_path, prs, slide_map, baseline, wb=wb))


def _validate_programmatic_layout(
    prs: pptx.Presentation,
    total_s14_pages: int,
    errors: List[str],
) -> None:
    """Validate Programmatic PS Governance Kickoff Deck slide layout and mutations."""
    expected_slides = 21 + total_s14_pages
    if len(prs.slides) != expected_slides:
        errors.append(
            f"Expected exactly {expected_slides} slides in Programmatic Governance Deck, found {len(prs.slides)}"
        )

    # Slide 1 (idx 0): Cover
    _check_slide1_cover(prs, is_programmatic=True, errors=errors)

    # Slide 2 (idx 1): Agenda — no stale "Sprint sign-off" and no standalone pill numbers 01..08
    if len(prs.slides) >= 2:
        s2_lines = _extract_slide_text(prs.slides[1])
        s2_blob = " ".join(s2_lines)
        if "Sprint sign-off" in s2_blob:
            errors.append("Slide 2 contains stale 'Sprint sign-off' text")
        stale_pills = sorted({line for line in s2_lines if line in _PROGRAMMATIC_PILL_NUMBERS})
        if stale_pills:
            errors.append(f"Slide 2 contains stale standalone pill number(s): {', '.join(stale_pills)}")

    # Slides 8-9 (idx 7, 8): no leftover "against the not-to-exceed" text
    for s_idx in (7, 8):
        if len(prs.slides) > s_idx:
            s_text = _slide_text_blob(prs.slides[s_idx])
            if "against the not-to-exceed" in s_text.lower():
                errors.append(f"Slide {s_idx + 1} contains leftover 'against the not-to-exceed' text")

    # Slide 12 (idx 11): Change Decision Matrix
    _check_change_decision_matrix(prs, slide_idx=11, errors=errors)

    # Slide 13 (idx 12): "Engagement Details" divider
    if len(prs.slides) >= 13:
        s13_text = _slide_text_blob(prs.slides[12])
        if "Engagement Details" not in s13_text:
            errors.append("Slide 13 is missing 'Engagement Details' divider")

    # Slide 14 (idx 13): "engagement at a glance" + 2 tables
    if len(prs.slides) >= 14:
        s14 = prs.slides[13]
        s14_text = _slide_text_blob(s14)
        if "engagement at a glance" not in s14_text.lower():
            errors.append("Slide 14 is missing 'engagement at a glance' title")
        if "[Client]" in s14_text:
            errors.append("Slide 14 contains unreplaced '[Client]' placeholder")
        table_count = sum(1 for s in s14.shapes if s.has_table)
        if table_count < 2:
            errors.append(f"Slide 14 expected 2 tables (Engagement Details + Client Stakeholders), found {table_count}")

    # Slides 15..14+P (idx 14..14+total_s14_pages-1): Deliverables pages
    _check_deliverables_pages(prs, start_idx=14, count=total_s14_pages, errors=errors)

    # Post-deliverables offsets
    offset = 14 + total_s14_pages
    _check_table_present(prs, offset + 4, "Initial Risk Register", errors)
    _check_table_present(prs, offset + 5, "Next Steps", errors)
    closing_idx = offset + 6
    if len(prs.slides) <= closing_idx:
        errors.append(f"Missing closing slide at position {closing_idx + 1}")


def check_governance_deck_traceability(
    model: GovernanceDeckModel,
    pptx_path: Path,
    baseline: Optional[StartupKitBaseline] = None,
    wb: Optional[WorkbookModel] = None,
) -> List[str]:
    """Validate structural correctness, placeholder eradication, and traceability for Governance Deck (HTL-72 / DCK-02)."""
    errors: List[str] = []

    if not pptx_path.exists():
        return [f"Presentation file does not exist: {pptx_path}"]

    try:
        prs = pptx.Presentation(str(pptx_path))
    except Exception as e:
        return [f"Failed to open presentation: {e}"]

    from src.generators.client_deck.writer import chunk_workstreams_for_deliverables_table
    chunks_s14 = chunk_workstreams_for_deliverables_table(model.slide14.workstreams)
    total_s14_pages = len(chunks_s14)
    is_programmatic = _is_programmatic_contract(model.contract_type)
    numeric_facts = extract_deck_numeric_facts(baseline) if baseline is not None else None

    if is_programmatic:
        _validate_programmatic_layout(prs, total_s14_pages, errors)
        offset = 14 + total_s14_pages
        s14_deliv_indices = list(range(14, offset))
        risk_idx = offset + 4
        if baseline is not None:
            errors.extend(check_programmatic_overview_stakeholders(prs, 13, baseline))
            errors.extend(check_deliverables_ids_and_names(prs, s14_deliv_indices, baseline))
            errors.extend(
                check_risk_register_content(
                    prs,
                    risk_idx,
                    baseline,
                    numeric_facts=numeric_facts,
                    check_dates=True,
                )
            )
        prog_slide_map: Dict[int, List[int]] = {
            1: [0],
            11: [11],
            14: s14_deliv_indices,
            18: [risk_idx],
            19: [offset + 5],
        }
        _check_manifest(pptx_path, model, errors, prs=prs, slide_map=prog_slide_map, baseline=baseline, wb=wb)
        return errors

    # --- Project Layout Branch ---
    # 1. Slide Count
    rows_s15 = model.slide15.rows
    max_per_page = len(rows_s15) if len(rows_s15) <= 7 else 4
    chunks_s15 = [rows_s15[i : i + max_per_page] for i in range(0, len(rows_s15), max_per_page)] if rows_s15 else [[]]
    total_s15_pages = len(chunks_s15)
    expected_slides = 18 + total_s14_pages + total_s15_pages

    if len(prs.slides) != expected_slides:
        errors.append(f"Expected exactly {expected_slides} slides in Governance Deck, found {len(prs.slides)}")

    # 2. Slide 1 Validation
    _check_slide1_cover(prs, is_programmatic=False, errors=errors)

    # 3. Slide 11 (Change Decision Matrix) Validation (HTL-109)
    _check_change_decision_matrix(prs, slide_idx=10, errors=errors)

    # 4. Slide 13 (Team Roster) Validation
    if len(prs.slides) >= 13:
        s13 = prs.slides[12]
        s13_text = " ".join([s.text_frame.text for s in s13.shapes if s.has_text_frame])
        if "The people delivering this project" not in s13_text:
            errors.append("Slide 13 title is missing 'The people delivering this project'")
        if "The people delivering your project" in s13_text:
            errors.append("Slide 13 title still contains 'The people delivering your project'")

    # 5. Slide 14 (Why We're Here) Validation
    if len(prs.slides) >= 14:
        s14 = prs.slides[13]
        s14_text = " ".join([s.text_frame.text for s in s14.shapes if s.has_text_frame])
        if "[Pre-filled:" in s14_text:
            errors.append("Slide 14 contains unreplaced '[Pre-filled:' placeholders")

    # 6. Slide 15 (What We Deliver) Validation
    _check_deliverables_pages(prs, start_idx=14, count=total_s14_pages, errors=errors)

    # 7. Slide 16 (Acceptance Criteria) Validation
    for p_idx in range(total_s15_pages):
        s16_idx = 14 + total_s14_pages + p_idx
        if len(prs.slides) > s16_idx:
            s16 = prs.slides[s16_idx]
            table_found = any(s.has_table for s in s16.shapes)
            if not table_found:
                errors.append(f"Slide {s16_idx + 1} is missing Deliverable Acceptance Criteria table")
            s16_text = " ".join([s.text_frame.text for s in s16.shapes if s.has_text_frame])
            if "Deliverable acceptance criteria" not in s16_text:
                errors.append(f"Slide {s16_idx + 1} is missing title 'Deliverable acceptance criteria'")

    # 8. Slide 17 (How Milestone Acceptance Works) Validation
    s17_idx = 14 + total_s14_pages + total_s15_pages
    if len(prs.slides) > s17_idx:
        s17 = prs.slides[s17_idx]
        s17_text = " ".join([s.text_frame.text for s in s17.shapes if s.has_text_frame])
        if "How milestone acceptance works" not in s17_text:
            errors.append("Slide 17 is missing title 'How milestone acceptance works'")
        if "[Pre-filled:" in s17_text or "[CONFIRMATION REQUIRED]" in s17_text:
            errors.append("Slide 17 contains unreplaced placeholder text")

    # 9. Slide 18 (Approach) Validation
    s18_idx = 15 + total_s14_pages + total_s15_pages
    if len(prs.slides) > s18_idx:
        s18 = prs.slides[s18_idx]
        s18_text = " ".join([s.text_frame.text for s in s18.shapes if s.has_text_frame])
        if "Approach" not in s18_text:
            errors.append("Slide 18 is missing title 'Approach'")
        if "[Pre-filled:" in s18_text or "[CONFIRMATION REQUIRED]" in s18_text:
            errors.append("Slide 18 contains unreplaced placeholder text")

    # 10. Slide 19 (Risk Register) Validation
    _check_table_present(prs, 16 + total_s14_pages + total_s15_pages, "Initial Risk Register", errors)

    # 11. Slide 20 (Next Steps) Validation
    _check_table_present(prs, 17 + total_s14_pages + total_s15_pages, "Next Steps", errors)

    # 12. DCK-02 content checks (B1 deliverables, B2 acceptance criteria, B3 risk register + dates) & manifest
    s14_deliv_indices = list(range(14, 14 + total_s14_pages))
    s15_ac_indices = list(range(14 + total_s14_pages, 14 + total_s14_pages + total_s15_pages))
    risk_idx = 16 + total_s14_pages + total_s15_pages
    if baseline is not None:
        errors.extend(check_deliverables_ids_and_names(prs, s14_deliv_indices, baseline))
        errors.extend(check_governance_acceptance_criteria_table(prs, s15_ac_indices, baseline, wb=wb))
        errors.extend(
            check_risk_register_content(
                prs,
                risk_idx,
                baseline,
                numeric_facts=numeric_facts,
                check_dates=True,
            )
        )

    proj_slide_map: Dict[int, List[int]] = {
        1: [0],
        11: [10],
        13: [13],
        14: s14_deliv_indices,
        15: s15_ac_indices,
        16: [14 + total_s14_pages + total_s15_pages],
        17: [15 + total_s14_pages + total_s15_pages],
        18: [risk_idx],
        19: [17 + total_s14_pages + total_s15_pages],
    }
    _check_manifest(pptx_path, model, errors, prs=prs, slide_map=proj_slide_map, baseline=baseline, wb=wb)

    return errors
