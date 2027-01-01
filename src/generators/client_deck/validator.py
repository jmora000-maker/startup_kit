"""Traceability and artifact validator for Client Kickoff Deck (OUT-14)."""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
import pptx

from src.config import CLIENT_DECK_TEMPLATE_PATH
from src.core.models import StartupKitBaseline, ValidationFinding
from src.generators.deck_content_trace import (
    check_client_next_steps_owners,
    check_deliverables_ids_and_names,
    check_risk_register_content,
    extract_slide_text as _extract_slide_text,
    slide_text_blob as _slide_text_blob,
    validate_manifest_entries,
)
from src.generators.deck_numeric_facts import (
    DeckNumericFacts,
    extract_deck_numeric_facts,
    format_sprint_cadence_phrase,
    validate_risk_target_dates,
)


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


def _check_slide12_risk_dates(
    prs: pptx.Presentation,
    offset: int,
    numeric_facts: DeckNumericFacts,
) -> List[str]:
    """Validate rendered Slide 12 target dates against DeckNumericFacts.risk_due_dates (DCK-04)."""
    s12_idx = 11 + offset
    if len(prs.slides) <= s12_idx:
        return []
    table_shape = next((s for s in prs.slides[s12_idx].shapes if s.has_table), None)
    if table_shape is None:
        return []
    rendered_risks: List[Tuple[str, str]] = []
    for row in list(table_shape.table.rows)[1:]:
        if len(row.cells) < 4:
            continue
        desc_text = row.cells[0].text.strip()
        if desc_text.startswith("[No non-commercial risks"):
            continue
        target_text = row.cells[3].text.strip()
        m = re.match(r"^([A-Za-z0-9_-]+):\s", desc_text)
        if m:
            rendered_risks.append((m.group(1), target_text))
    if not rendered_risks:
        return []
    return validate_risk_target_dates(rendered_risks, numeric_facts)


def _check_programmatic_client_slides(
    prs: pptx.Presentation,
    offset: int,
    *,
    numeric_facts: Optional[DeckNumericFacts] = None,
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

    # Slide 8 (idx 7 + offset): cadence header derived from baseline sprint_cadence_weeks,
    # or allowlisted as 'two-week sprints' template default when unstated (DCK-04).
    s8_idx = 7 + offset
    if len(prs.slides) > s8_idx:
        s8_text = _slide_text_blob(prs.slides[s8_idx]).lower()
        stated_weeks = numeric_facts.sprint_cadence_weeks if numeric_facts is not None else None
        if stated_weeks is not None:
            expected_phrase = format_sprint_cadence_phrase(stated_weeks).lower()
            numeric_phrase = f"{stated_weeks}-week sprints"
            if expected_phrase not in s8_text and numeric_phrase not in s8_text:
                errors.append(
                    f"Programmatic Slide {s8_idx + 1} cadence header does not match stated baseline "
                    f"cadence '{expected_phrase}'."
                )
        elif "two-week sprints" not in s8_text:
            errors.append(
                f"Programmatic Slide {s8_idx + 1} is missing allowlisted default 'two-week sprints' header"
            )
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

    # 1b. Programmatic-variant mutated slide assertions & DCK-04 checks
    numeric_facts = extract_deck_numeric_facts(baseline)
    src_tmpl = template_path or CLIENT_DECK_TEMPLATE_PATH
    offset = 0
    if src_tmpl.exists():
        tmpl_len = len(pptx.Presentation(str(src_tmpl)).slides)
        offset = max(0, len(prs.slides) - tmpl_len)

    if is_programmatic and src_tmpl.exists():
        for err in _check_programmatic_client_slides(prs, offset, numeric_facts=numeric_facts):
            findings.append(
                ValidationFinding(
                    invariant_id="INV-29",
                    severity="error",
                    message=err,
                )
            )

    # 1c. DCK-04 Slide 12 risk target_date validation against DeckNumericFacts.risk_due_dates
    for err in _check_slide12_risk_dates(prs, offset, numeric_facts):
        findings.append(
            ValidationFinding(
                invariant_id="DCK-04",
                severity="error",
                message=err,
            )
        )

    # 1d. DCK-02 non-numeric content checks (B1 deliverables, B3 risk register, B4b next-step owners)
    s6_indices = list(range(5, 5 + offset + 1))
    for err in check_deliverables_ids_and_names(prs, s6_indices, baseline):
        findings.append(ValidationFinding(invariant_id="DCK-02", severity="error", message=err))

    for err in check_risk_register_content(prs, 11 + offset, baseline):
        findings.append(ValidationFinding(invariant_id="DCK-02", severity="error", message=err))

    for err in check_client_next_steps_owners(prs, 14 + offset, baseline):
        findings.append(ValidationFinding(invariant_id="DCK-02", severity="error", message=err))

    # 2. Manifest check (existence + baseline resolution + rendered PPTX presence, DCK-02)
    mf_path = manifest_path or deck_path.with_name(f"{deck_path.stem}.trace.json")
    if not mf_path.exists():
        findings.append(
            ValidationFinding(
                invariant_id="INV-26",
                severity="error",
                message=f"Companion trace manifest missing at {mf_path}",
            )
        )
    else:
        slide_map: Dict[int, List[int]] = {
            1: [0],
            5: [4],
            6: s6_indices,
            12: [11 + offset],
            15: [14 + offset],
        }
        for err in validate_manifest_entries(mf_path, prs, slide_map, baseline):
            findings.append(
                ValidationFinding(
                    invariant_id="DCK-02",
                    severity="error",
                    message=err,
                )
            )

    return findings
