"""Shared non-numeric content-traceability checks for Client and Governance decks (DCK-02)."""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import pptx

from src.core.models import (
    Deliverable,
    GovernanceContext,
    Milestone,
    ProjectStartupCharter,
    SOWInterpretationSummary,
    StartupKitBaseline,
)
from src.generators.deck_numeric_facts import DeckNumericFacts, validate_risk_target_dates
from src.generators.pmo_workbook.rows import WorkbookModel

_DELIV_LINE_RE = re.compile(r"^(DEL-\d+)[\s:]+(.+)$", re.IGNORECASE)
_RISK_CELL_RE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$", re.DOTALL)
_DUE_SUFFIX_RE = re.compile(r"\s*\(Due:\s*[^)]*\)\s*$", re.IGNORECASE)
_GATE_SUFFIX_RE = re.compile(r"\s*\[Gate:\s*[^\]]*\]\s*$", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_DELIVERABLE_FIELD_ALIASES = {
    "id": "id",
    "name": "name",
    "description": "description",
    "acceptance criteria": "acceptance_criteria",
    "rejection / rework path": "rejection_rework_path",
    "review window": "review_window",
}

_KIT_HEADER_FIELDS = {"client_sponsor", "project_name"}
_NEXT_STEP_FIELDS = {"action", "owner", "due"}
_WBS_TRACE_FIELDS = {"deliverables", "milestone id", "name"}


def extract_slide_text(slide) -> List[str]:
    """Extract all non-empty text lines from text frames and table cells in a slide."""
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


def slide_text_blob(slide) -> str:
    """Join all text frames and table cell lines in a slide into a single searchable string."""
    return " ".join(extract_slide_text(slide))


def _norm(text: str) -> str:
    """Collapse whitespace, normalize DEL-xx: delimiters, strip, and lowercase."""
    collapsed = _WS_RE.sub(" ", (text or "")).strip().lower()
    return re.sub(r"\b(del-\d+):\s*", r"\1 ", collapsed)


def _text_matches(rendered: str, expected: str, *, min_prefix: int = 32) -> bool:
    """Compare rendered cell text against expected baseline text, tolerating writer truncation."""
    r = _norm(rendered).rstrip(".…")
    e = _norm(expected).rstrip(".…")
    if not r and not e:
        return True
    if not r or not e:
        return False
    if r == e or r in e or e in r:
        return True
    if len(r) >= min_prefix and e.startswith(r):
        return True
    if len(e) >= min_prefix and r.startswith(e):
        return True
    return False


def _snippet_in_blob(snippet: str, blob_norm: str, *, min_prefix: int = 36) -> bool:
    """Return True when a normalized snippet (or its leading prefix if long) appears in blob_norm."""
    s = _norm(snippet).rstrip(".…")
    if not s or len(s) < 3:
        return True
    if s in blob_norm:
        return True
    if len(s) > min_prefix and s[:min_prefix].rstrip() in blob_norm:
        return True
    return False


def resolve_trace_ref_on_baseline(
    trace: Dict[str, Any],
    baseline: StartupKitBaseline,
    wb: Optional[WorkbookModel] = None,
) -> bool:
    """Return True if a TraceRef dict resolves to a real field/record on baseline (or wb)."""
    artifact = (trace.get("artifact") or "").strip()
    locator = (trace.get("locator") or "").strip()
    key = (trace.get("key") or "").strip()
    field = (trace.get("field") or "").strip()
    if not artifact or not field:
        return False

    art_l = artifact.lower()
    loc_l = locator.lower()
    key_l = key.lower()
    field_l = field.lower()

    # 1. Charter
    if art_l == "charter" or (art_l == "kit" and loc_l == "charter"):
        if field in ProjectStartupCharter.model_fields:
            return True
        return field in type(baseline).model_fields

    # 2. GovernanceContext
    if art_l == "governancecontext":
        return field in GovernanceContext.model_fields

    # 3. SOWInterpretation
    if art_l == "sowinterpretation" or (art_l == "kit" and loc_l == "sow interpretation"):
        return field in SOWInterpretationSummary.model_fields

    # 4. Kit Header / Scope Baseline / Next Steps
    if art_l == "kit" and loc_l == "header table":
        return field_l in _KIT_HEADER_FIELDS
    if art_l == "kit" and loc_l == "scope baseline":
        return field_l == "contract_type"
    if art_l == "kit" and loc_l == "next steps":
        return field_l in _NEXT_STEP_FIELDS
    if art_l == "baseline" and loc_l == "open items":
        return field_l in _NEXT_STEP_FIELDS

    # 5. Deliverables
    if art_l == "kit" and loc_l == "deliverables":
        mapped = _DELIVERABLE_FIELD_ALIASES.get(field_l, field)
        if mapped not in Deliverable.model_fields:
            return False
        if key_l == "deliverables":
            return True
        return any((d.id or "").strip().upper() == key.upper() for d in (baseline.deliverables or []))

    # 6. Milestones
    if art_l == "kit" and loc_l == "milestones":
        return field in Milestone.model_fields
    if art_l == "milestones" and loc_l == "phase / milestone":
        return field_l == "deliverables"

    # 7. RAID / Risks
    if art_l == "raid" or (art_l == "workbook" and loc_l == "raid log"):
        raid_match = next(
            (r for r in (baseline.raid_items or []) if (r.id or "").strip().upper() == key.upper()),
            None,
        )
        if raid_match is not None:
            return field in type(raid_match).model_fields
        # Handle client_deck/builder.py:622 synthetic RSK-0x IDs when r.id is None
        if re.match(r"^RSK-\d+$", key.strip(), re.IGNORECASE):
            from src.core.models import RiskAssumption
            if field in RiskAssumption.model_fields and any(not r.id for r in (baseline.raid_items or [])):
                return True
        return False

    # 8. Workbook WBS
    if art_l == "workbook" and loc_l == "wbs":
        return field_l in _WBS_TRACE_FIELDS

    return False


def _extract_entry_check_snippets(entry: Dict[str, Any]) -> List[str]:
    """Derive concrete value snippets from a trace manifest entry to search on its claimed slide."""
    displayed = (entry.get("displayed_value") or "").strip()
    element = (entry.get("element") or "").strip()
    values = entry.get("values")

    # Skip pure placeholder/empty markers
    def _is_skippable(s: str) -> bool:
        st = s.strip()
        if not st or len(st) < 3:
            return True
        up = st.upper()
        if up in ("TBD", "N/A", "NONE"):
            return True
        if st.startswith("[") and st.endswith("]"):
            return True
        return False

    # Format-specific handling for structured compound manifest strings
    if element.startswith("Title"):
        parts = [p.strip() for p in displayed.splitlines() if p.strip()]
        return [p for p in parts if not _is_skippable(p)]

    if element.startswith("Risk Row ") or element.startswith("Risk: "):
        parts = [p.strip() for p in displayed.split("|")]
        return [p for p in parts if not _is_skippable(p)]

    if element.startswith("Next Step Row ") or element.startswith("Next Step: "):
        cleaned = _DUE_SUFFIX_RE.sub("", displayed).strip()
        if ": " in cleaned:
            owner, action = cleaned.split(": ", 1)
            return [p for p in (owner.strip(), action.strip()) if not _is_skippable(p)]
        return [cleaned] if not _is_skippable(cleaned) else []

    if element.startswith("Deliverable: "):
        cleaned = _GATE_SUFFIX_RE.sub("", displayed).strip()
        m = re.match(r"^(DEL-\d+)\s*\(([^)]+)\):\s*(.*)$", cleaned, re.IGNORECASE)
        if m:
            out = [m.group(1).strip(), m.group(2).strip()]
            for ac in m.group(3).split("|"):
                if not _is_skippable(ac):
                    out.append(ac.strip())
            return [p for p in out if not _is_skippable(p)]

    if element.startswith("Change Decision Matrix: "):
        parts = [p.strip() for p in displayed.split("|")]
        return [p for p in parts if not _is_skippable(p)]

    if element.startswith("Workstream"):
        raw = values if isinstance(values, list) and values else re.split(r"[\n;]+", displayed)
        return [p.strip() for p in raw if not _is_skippable(p)]

    if isinstance(values, list) and values:
        # For narrative entries (like Slide 16), split into sentences/lines
        out: List[str] = []
        for v in values:
            for line in str(v).splitlines():
                line_c = re.sub(r"\*\*", "", line).strip()
                if not _is_skippable(line_c):
                    out.append(line_c)
        return out

    parts = [p.strip() for p in re.split(r"[\n;]+", displayed) if not _is_skippable(p)]
    return parts


def validate_manifest_entries(
    manifest_path: Path,
    prs: pptx.Presentation,
    slide_map: Dict[int, List[int]],
    baseline: StartupKitBaseline,
    wb: Optional[WorkbookModel] = None,
) -> List[str]:
    """Validate every entry in a .trace.json manifest against baseline and rendered PPTX slides."""
    errors: List[str] = []
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"DCK-02 manifest unreadable at {manifest_path}: {exc}"]

    entries = data.get("entries")
    if not isinstance(entries, list) or len(entries) == 0:
        return [f"DCK-02 trace manifest has 0 entries at {manifest_path}"]

    # Cache normalized text blobs per slide index
    blob_cache: Dict[int, str] = {}

    def _get_blob(indices: Sequence[int]) -> str:
        parts: List[str] = []
        for idx in indices:
            if idx < len(prs.slides):
                if idx not in blob_cache:
                    blob_cache[idx] = _norm(slide_text_blob(prs.slides[idx]))
                parts.append(blob_cache[idx])
        return " ".join(parts)

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        element = entry.get("element", "<unknown>")
        slide_num = entry.get("slide")
        traces = entry.get("traces") or []

        # (A1) Every trace ref must resolve on baseline
        displayed_str = (entry.get("displayed_value") or "").strip()
        is_no_risks_placeholder = displayed_str.startswith("[No non-commercial risks")
        for tr in traces:
            if is_no_risks_placeholder and (tr.get("artifact") or "").lower() in ("raid", "workbook"):
                continue
            if not resolve_trace_ref_on_baseline(tr, baseline, wb=wb):
                errors.append(
                    f"DCK-02 manifest dangling baseline reference on '{element}' (slide {slide_num}): "
                    f"artifact='{tr.get('artifact')}', locator='{tr.get('locator')}', "
                    f"key='{tr.get('key')}', field='{tr.get('field')}'"
                )

        # (A2) Recorded displayed value must appear on the claimed rendered slide(s)
        slide_indices = slide_map.get(slide_num)
        if not slide_indices:
            continue  # Slide intentionally omitted in this variant (e.g., Programmatic Gov S13/S15/S16/S17)

        blob = _get_blob(slide_indices)
        if not blob:
            continue

        snippets = _extract_entry_check_snippets(entry)
        is_narrative_entry = element.startswith("Acceptance Process Narrative")
        if is_narrative_entry and snippets:
            if not any(_snippet_in_blob(snip, blob) for snip in snippets):
                rendered_slides = ",".join(str(i + 1) for i in slide_indices)
                errors.append(
                    f"DCK-02 manifest displayed value missing from rendered slide(s) [{rendered_slides}] "
                    f"for '{element}': '{snippets[0][:80]}'"
                )
        else:
            for snip in snippets:
                if not _snippet_in_blob(snip, blob):
                    rendered_slides = ",".join(str(i + 1) for i in slide_indices)
                    errors.append(
                        f"DCK-02 manifest displayed value missing from rendered slide(s) [{rendered_slides}] "
                        f"for '{element}': '{snip[:80]}'"
                    )
                    break  # One finding per mismatched entry keeps output concise

    return errors


def check_deliverables_ids_and_names(
    prs: pptx.Presentation,
    slide_indices: Sequence[int],
    baseline: StartupKitBaseline,
) -> List[str]:
    """(B1) Confirm every rendered DEL-xx id + name matches baseline.deliverables."""
    errors: List[str] = []
    deliv_by_id = {
        (d.id or "").strip().upper(): (d.name or "").strip()
        for d in (baseline.deliverables or [])
        if d.id
    }
    if not deliv_by_id:
        return errors

    for slide_idx in slide_indices:
        if slide_idx >= len(prs.slides):
            continue
        slide = prs.slides[slide_idx]
        for shape in slide.shapes:
            if not shape.has_table:
                continue
            for row in list(shape.table.rows)[1:]:
                for cell in row.cells:
                    for raw_line in cell.text.splitlines():
                        line = re.sub(r"^[•\-\*]\s*", "", raw_line.strip())
                        m = _DELIV_LINE_RE.match(line)
                        if not m:
                            continue
                        del_id = m.group(1).upper()
                        rendered_name = m.group(2).strip()
                        if del_id not in deliv_by_id:
                            errors.append(
                                f"DCK-02 Slide {slide_idx + 1} deliverable ID '{del_id}' not found in baseline.deliverables"
                            )
                        elif not _text_matches(rendered_name, deliv_by_id[del_id]):
                            errors.append(
                                f"DCK-02 Slide {slide_idx + 1} deliverable '{del_id}' name mismatch: "
                                f"rendered '{rendered_name}' vs baseline '{deliv_by_id[del_id]}'"
                            )
    return errors


def check_governance_acceptance_criteria_table(
    prs: pptx.Presentation,
    slide_indices: Sequence[int],
    baseline: StartupKitBaseline,
    wb: Optional[WorkbookModel] = None,
) -> List[str]:
    """(B2) Confirm Governance Acceptance Criteria rows match baseline.deliverables and wb.wbs_rows."""
    errors: List[str] = []
    deliv_by_id = {
        (d.id or "").strip().upper(): d
        for d in (baseline.deliverables or [])
        if d.id
    }
    wbs_gates_by_deliv: Dict[str, Set[str]] = {}
    if wb is not None:
        for row in (wb.wbs_rows or []):
            did = (getattr(row, "deliverable_id", "") or "").strip().upper()
            mid = (getattr(row, "milestone_id", "") or "").strip().upper()
            if did and mid:
                wbs_gates_by_deliv.setdefault(did, set()).add(mid)

    for slide_idx in slide_indices:
        if slide_idx >= len(prs.slides):
            continue
        table_shape = next((s for s in prs.slides[slide_idx].shapes if s.has_table), None)
        if table_shape is None:
            continue
        for row in list(table_shape.table.rows)[1:]:
            if len(row.cells) < 3:
                continue
            col0_lines = [ln.strip() for ln in row.cells[0].text.splitlines() if ln.strip()]
            if not col0_lines:
                continue
            if len(row.cells) >= 4:
                del_id = row.cells[0].text.strip().upper()
                rendered_name = row.cells[1].text.strip()
                rendered_ac = row.cells[2].text.strip()
                rendered_gate = row.cells[3].text.strip().upper()
            else:
                # Real Governance Acceptance Criteria table layout: 3 columns
                # [0] = "DEL-xx\nDeliverable Name", [1] = Acceptance Criteria, [2] = Milestone Gate
                del_id = col0_lines[0].upper()
                rendered_name = " ".join(col0_lines[1:]).strip()
                rendered_ac = row.cells[1].text.strip()
                rendered_gate = row.cells[2].text.strip().upper()
            if not del_id or del_id.startswith("["):
                continue

            d = deliv_by_id.get(del_id)
            if d is None:
                errors.append(
                    f"DCK-02 Slide {slide_idx + 1} Acceptance Criteria row references unknown deliverable '{del_id}'"
                )
                continue

            if not _text_matches(rendered_name, d.name or ""):
                errors.append(
                    f"DCK-02 Slide {slide_idx + 1} Acceptance Criteria deliverable '{del_id}' name mismatch: "
                    f"rendered '{rendered_name}' vs baseline '{d.name}'"
                )

            if d.acceptance_criteria and rendered_ac and not rendered_ac.startswith("["):
                expected_acs = [_norm(ac) for ac in d.acceptance_criteria if (ac or "").strip()]
                ac_lines = [
                    re.sub(r"^[•\-\*]\s*", "", ln.strip())
                    for ln in rendered_ac.splitlines()
                    if ln.strip()
                ]
                for ac_line in ac_lines:
                    if not any(_text_matches(ac_line, exp, min_prefix=20) for exp in expected_acs):
                        errors.append(
                            f"DCK-02 Slide {slide_idx + 1} Acceptance Criteria mismatch for '{del_id}': "
                            f"rendered '{ac_line[:80]}' not found in baseline acceptance_criteria"
                        )
                        break

            if wbs_gates_by_deliv and del_id in wbs_gates_by_deliv:
                allowed_gates = wbs_gates_by_deliv[del_id]
                if rendered_gate and rendered_gate not in ("TBD", "—", "-") and rendered_gate not in allowed_gates:
                    errors.append(
                        f"DCK-02 Slide {slide_idx + 1} Acceptance Criteria milestone gate mismatch for '{del_id}': "
                        f"rendered '{rendered_gate}' vs wb.wbs_rows {sorted(allowed_gates)}"
                    )
    return errors


def check_risk_register_content(
    prs: pptx.Presentation,
    slide_idx: int,
    baseline: StartupKitBaseline,
    *,
    numeric_facts: Optional[DeckNumericFacts] = None,
    check_dates: bool = False,
) -> List[str]:
    """(B3) Confirm rendered Risk Register rows match baseline.raid_items (description, mitigation, optional dates)."""
    errors: List[str] = []
    if len(prs.slides) <= slide_idx:
        return errors
    table_shape = next((s for s in prs.slides[slide_idx].shapes if s.has_table), None)
    if table_shape is None:
        return errors

    raid_by_id = {
        (r.id or "").strip().upper(): r
        for r in (baseline.raid_items or [])
        if r.id
    }
    rendered_dates: List[Tuple[str, str]] = []

    for row in list(table_shape.table.rows)[1:]:
        if len(row.cells) < 4:
            continue
        col0 = row.cells[0].text.strip()
        if col0.startswith("[No non-commercial risks"):
            continue
        m = _RISK_CELL_RE.match(col0)
        if not m:
            continue
        risk_id = m.group(1).strip().upper()
        rendered_desc = m.group(2).strip()
        rendered_mit = row.cells[2].text.strip()
        rendered_target = row.cells[3].text.strip()
        rendered_dates.append((m.group(1).strip(), rendered_target))

        r = raid_by_id.get(risk_id)
        if r is None:
            errors.append(
                f"DCK-02 Slide {slide_idx + 1} Risk Register references unknown RAID ID '{m.group(1).strip()}'"
            )
            continue

        if not _text_matches(rendered_desc, r.description or ""):
            errors.append(
                f"DCK-02 Slide {slide_idx + 1} Risk Register '{r.id}' description mismatch: "
                f"rendered '{rendered_desc[:80]}' vs baseline '{(r.description or '')[:80]}'"
            )

        expected_mit = (r.mitigation_or_response or "").strip()
        if expected_mit:
            if not _text_matches(rendered_mit, expected_mit):
                errors.append(
                    f"DCK-02 Slide {slide_idx + 1} Risk Register '{r.id}' mitigation mismatch: "
                    f"rendered '{rendered_mit[:80]}' vs baseline '{expected_mit[:80]}'"
                )
        elif rendered_mit and _norm(rendered_mit) not in ("tbd", "[none specified]", "[confirmation required]", "monitor and escalate as needed"):
            errors.append(
                f"DCK-02 Slide {slide_idx + 1} Risk Register '{r.id}' mitigation mismatch: "
                f"rendered '{rendered_mit[:80]}' but baseline mitigation_or_response is empty"
            )

    if check_dates and numeric_facts is not None and rendered_dates:
        for err in validate_risk_target_dates(rendered_dates, numeric_facts):
            errors.append(err)

    return errors


def _client_display_name(baseline: StartupKitBaseline) -> str:
    if baseline.charter and baseline.charter.client_name and not baseline.charter.client_name.startswith("["):
        return baseline.charter.client_name
    return "Client"


def check_programmatic_overview_stakeholders(
    prs: pptx.Presentation,
    slide_idx: int,
    baseline: StartupKitBaseline,
) -> List[str]:
    """(B4a) Confirm Programmatic Governance Slide 14 Overview stakeholder names trace to baseline or fallbacks."""
    errors: List[str] = []
    if len(prs.slides) <= slide_idx:
        return errors

    tables = [s.table for s in prs.slides[slide_idx].shapes if s.has_table]
    if len(tables) < 2:
        return errors

    client_name = _client_display_name(baseline)
    allowed_names: Set[str] = {
        _norm(f"{client_name} Executive"),
        _norm(f"{client_name} Product Owner"),
        _norm(f"{client_name} Sign-Off Lead"),
        _norm(f"{client_name} Tech Lead"),
        _norm("Delivery Lead"),
    }
    for s in (baseline.stakeholders or []):
        if s.name and not s.name.startswith("["):
            allowed_names.add(_norm(s.name))
    if baseline.charter and baseline.charter.delivery_manager and not baseline.charter.delivery_manager.startswith("["):
        allowed_names.add(_norm(baseline.charter.delivery_manager))

    stake_table = tables[1]
    for row in list(stake_table.rows)[1:]:
        if len(row.cells) < 2:
            continue
        role_label = row.cells[0].text.strip()
        rendered_name = row.cells[1].text.strip()
        if not rendered_name or rendered_name.startswith("["):
            continue
        if _norm(rendered_name) not in allowed_names:
            errors.append(
                f"DCK-02 Slide {slide_idx + 1} stakeholder '{role_label}' name '{rendered_name}' "
                f"not found in baseline.stakeholders or documented role fallbacks"
            )
    return errors


def check_client_next_steps_owners(
    prs: pptx.Presentation,
    slide_idx: int,
    baseline: StartupKitBaseline,
) -> List[str]:
    """(B4b) Confirm Client Slide 15 Next Steps owner names trace to baseline or documented fallbacks."""
    errors: List[str] = []
    if len(prs.slides) <= slide_idx:
        return errors
    table_shape = next((s for s in prs.slides[slide_idx].shapes if s.has_table), None)
    if table_shape is None:
        return errors

    client_name = _client_display_name(baseline)
    allowed_owners: Set[str] = {
        _norm(f"{client_name} Lead"),
        _norm("Delivery Manager"),
        _norm("PMO Lead"),
    }
    for s in (baseline.stakeholders or []):
        if s.name and not s.name.startswith("["):
            allowed_owners.add(_norm(s.name))
    if baseline.charter:
        for role_val in (
            baseline.charter.delivery_manager,
            baseline.charter.talent_pm,
            baseline.charter.pmo_lead,
        ):
            if role_val and not role_val.startswith("["):
                allowed_owners.add(_norm(role_val))

    for row in list(table_shape.table.rows)[1:]:
        if len(row.cells) < 1:
            continue
        rendered_owner = row.cells[0].text.strip()
        if not rendered_owner or rendered_owner.startswith("["):
            continue
        if _norm(rendered_owner) not in allowed_owners:
            errors.append(
                f"DCK-02 Slide {slide_idx + 1} Next Steps owner '{rendered_owner}' "
                f"not found in baseline.stakeholders or documented role fallbacks"
            )
    return errors
