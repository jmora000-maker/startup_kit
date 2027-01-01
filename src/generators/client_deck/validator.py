"""Traceability and artifact validator for Client Kickoff Deck (OUT-14)."""

from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
import pptx

from src.config import CLIENT_DECK_TEMPLATE_PATH
from src.core.models import StartupKitBaseline, ValidationFinding


PROJECT_BOILERPLATE_SLIDE_INDICES = [1, 2, 3, 6, 7, 8, 9, 10, 12, 13, 15]  # Slides 2,3,4,7,8,9,10,11,13,14,16
PROGRAMMATIC_BOILERPLATE_SLIDE_INDICES = [1, 3, 6, 9, 10, 12, 13, 15]  # Excludes Slides 3, 8, 9 (mutated for Programmatic)
BOILERPLATE_SLIDE_INDICES = PROJECT_BOILERPLATE_SLIDE_INDICES

PROGRAMMATIC_SLIDE9_PILLS = (
    "DAILY",
    "SPRINT PLANNING",
    "SPRINT DEMO & ACCEPTANCE",
    "GOVERNANCE",
)


def _is_programmatic_contract(contract_type: Optional[str]) -> bool:
    """Return True when contract_type designates a Programmatic/retainer engagement."""
    return bool(
        contract_type
        and any(k in contract_type.strip().lower() for k in ("programmatic", "retainer"))
    )


def _extract_slide_text(slide) -> List[str]:
    """Extract all text lines from text frames and table cells in a slide."""
    texts: List[str] = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            for p in shape.text_frame.paragraphs:
                t = p.text.strip()
                if t:
                    texts.append(t)
        elif shape.has_table:
            for row in shape.table.rows:
                for cell in row.cells:
                    t = cell.text.strip()
                    if t:
                        texts.append(t)
    return texts


def _slide_text_blob(slide) -> str:
    """Join all text frames and table cell lines in a slide into a single searchable string."""
    return " ".join(_extract_slide_text(slide))


def check_boilerplate_slides_unchanged(
    generated_prs: pptx.Presentation,
    template_path: Optional[Path] = None,
    slide_indices: Optional[List[int]] = None,
) -> Tuple[bool, List[str]]:
    """Assert that boilerplate slides have zero modified text frames."""
    src_tmpl = template_path or CLIENT_DECK_TEMPLATE_PATH
    if not src_tmpl.exists():
        return False, [f"Template not found at {src_tmpl}"]

    tmpl_prs = pptx.Presentation(str(src_tmpl))
    errors: List[str] = []
    indices = slide_indices if slide_indices is not None else PROJECT_BOILERPLATE_SLIDE_INDICES

    offset = max(0, len(generated_prs.slides) - len(tmpl_prs.slides))

    for tmpl_idx in indices:
        if tmpl_idx >= len(tmpl_prs.slides):
            continue
        gen_idx = tmpl_idx if tmpl_idx <= 4 else tmpl_idx + offset
        if gen_idx >= len(generated_prs.slides):
            errors.append(f"Slide index {gen_idx+1} out of bounds")
            continue

        gen_texts = _extract_slide_text(generated_prs.slides[gen_idx])
        tmpl_texts = _extract_slide_text(tmpl_prs.slides[tmpl_idx])

        if gen_texts != tmpl_texts:
            errors.append(
                f"Boilerplate Slide {gen_idx+1} modified: generated text does not match template. "
                f"Generated: {gen_texts[:2]}... vs Template: {tmpl_texts[:2]}..."
            )

    return len(errors) == 0, errors


def _check_programmatic_client_slides(
    prs: pptx.Presentation,
    offset: int,
) -> List[str]:
    """Validate Programmatic-specific mutations on Slides 3, 5, 6+, 8, and 9."""
    errors: List[str] = []

    # Slide 3 (idx 2): "Talent PM" must be replaced with "Product Manager"
    if len(prs.slides) > 2:
        s3_text = _slide_text_blob(prs.slides[2])
        if "Talent PM" in s3_text:
            errors.append("Programmatic Slide 3 still contains 'Talent PM'")
    else:
        errors.append("Programmatic Slide 3 out of bounds")

    # Slide 5 (idx 4): ENGAGEMENT OVERVIEW kicker and no unreplaced [Pre-filled: placeholders
    if len(prs.slides) > 4:
        s5_text = _slide_text_blob(prs.slides[4])
        if "ENGAGEMENT OVERVIEW" not in s5_text:
            errors.append("Programmatic Slide 5 is missing 'ENGAGEMENT OVERVIEW'")
        if "[Pre-filled:" in s5_text:
            errors.append("Programmatic Slide 5 contains unreplaced '[Pre-filled:' placeholder")
    else:
        errors.append("Programmatic Slide 5 out of bounds")

    # Slide 6+ (idx 5 .. 5 + offset): ENGAGEMENT OVERVIEW kicker and Focus column header
    for gen_idx in range(5, 5 + offset + 1):
        if gen_idx >= len(prs.slides):
            errors.append(f"Programmatic Slide {gen_idx + 1} out of bounds")
            continue
        s6_text = _slide_text_blob(prs.slides[gen_idx])
        if "ENGAGEMENT OVERVIEW" not in s6_text:
            errors.append(f"Programmatic Slide {gen_idx + 1} is missing 'ENGAGEMENT OVERVIEW'")
        if "Focus" not in s6_text:
            errors.append(f"Programmatic Slide {gen_idx + 1} is missing 'Focus' column header")
        if "[high level summary" in s6_text or "[Workstream or Feature" in s6_text:
            errors.append(f"Programmatic Slide {gen_idx + 1} contains unreplaced placeholder text")

    # Slide 8 (idx 7 + offset): rewritten sprint approach header
    s8_idx = 7 + offset
    if len(prs.slides) > s8_idx:
        s8_text = _slide_text_blob(prs.slides[s8_idx])
        if "two-week sprints" not in s8_text.lower():
            errors.append(f"Programmatic Slide {s8_idx + 1} is missing 'two-week sprints' header")
    else:
        errors.append(f"Programmatic Slide {s8_idx + 1} out of bounds")

    # Slide 9 (idx 8 + offset): 4 Programmatic operating rhythm pills
    s9_idx = 8 + offset
    if len(prs.slides) > s9_idx:
        s9_text = _slide_text_blob(prs.slides[s9_idx])
        for pill in PROGRAMMATIC_SLIDE9_PILLS:
            if pill not in s9_text:
                errors.append(f"Programmatic Slide {s9_idx + 1} is missing pill '{pill}'")
    else:
        errors.append(f"Programmatic Slide {s9_idx + 1} out of bounds")

    return errors


def check_client_deck_traceability(
    baseline: StartupKitBaseline,
    deck_path: Path,
    manifest_path: Optional[Path] = None,
    template_path: Optional[Path] = None,
) -> List[ValidationFinding]:
    """Execute complete traceability and invariant audit on generated Client Kickoff Deck."""
    findings: List[ValidationFinding] = []

    if not deck_path.exists():
        findings.append(
            ValidationFinding(
                invariant_id="INV-29",
                severity="error",
                message=f"Client Kickoff Deck file not found at {deck_path}",
            )
        )
        return findings

    prs = pptx.Presentation(str(deck_path))
    is_programmatic = _is_programmatic_contract(baseline.contract_type)
    indices = (
        PROGRAMMATIC_BOILERPLATE_SLIDE_INDICES
        if is_programmatic
        else PROJECT_BOILERPLATE_SLIDE_INDICES
    )

    # 1. Boilerplate preservation check
    is_boilerplate_ok, bp_errors = check_boilerplate_slides_unchanged(
        prs,
        template_path=template_path,
        slide_indices=indices,
    )
    for err in bp_errors:
        findings.append(
            ValidationFinding(
                invariant_id="INV-29",
                severity="error",
                message=err,
            )
        )

    # 1b. Programmatic-variant mutated slide assertions
    if is_programmatic:
        src_tmpl = template_path or CLIENT_DECK_TEMPLATE_PATH
        if src_tmpl.exists():
            tmpl_len = len(pptx.Presentation(str(src_tmpl)).slides)
            offset = max(0, len(prs.slides) - tmpl_len)
            for err in _check_programmatic_client_slides(prs, offset):
                findings.append(
                    ValidationFinding(
                        invariant_id="INV-29",
                        severity="error",
                        message=err,
                    )
                )

    # 2. Manifest check
    mf_path = manifest_path or deck_path.with_name(f"{deck_path.stem}.trace.json")
    if not mf_path.exists():
        findings.append(
            ValidationFinding(
                invariant_id="INV-26",
                severity="error",
                message=f"Companion trace manifest missing at {mf_path}",
            )
        )

    return findings
