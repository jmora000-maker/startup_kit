"""Tests for DCK-05 (LayoutProfile calibration & warning-only wiring) and DCK-06 (JSON geometry snapshots)."""

from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Set

import pptx
import pytest

from src.generators.client_deck import (
    export_client_deck,
    get_client_deck_target_slides,
)
from src.generators.governance_deck import (
    export_governance_deck,
    get_governance_deck_target_slides,
)
from src.generators.pmo_workbook.builder import build_workbook_model
from src.tools.deck_checks import (
    CLIENT_GOV_LAYOUT_PROFILE,
    ONBOARDING_LAYOUT_PROFILE,
    _rect,
    _table_estimate,
    check_inv32,
    classify_layout_violation,
)
from tests.deck_bundle import load_baseline

SNAPSHOT_DIR = Path(__file__).resolve().parent / "snapshots" / "deck_layout"
DCK06_CASES = [
    ("arc_genomics", "client", "project", "Fixed Bid"),
    ("arc_genomics", "client", "programmatic", "Programmatic"),
    ("arc_genomics", "governance", "project", "Fixed Bid"),
    ("arc_genomics", "governance", "programmatic", "Programmatic"),
]


def _extract_slide_no(msg: str) -> int:
    m = re.match(r"^Slide (\d+)\b", msg)
    return int(m.group(1)) if m else 0


def _violation_key(msg: str) -> str:
    cat = classify_layout_violation(msg)
    m_shape = re.search(r"(?:shape|text frame|table) '([^']+)'", msg)
    shape = m_shape.group(1) if m_shape else "unknown"
    return f"{cat}:{shape}"


def build_layout_snapshot(
    prs: Any,
    target_slides: Set[int],
    *,
    fixture: str,
    deck_type: str,
    variant: str,
    contract_type: str,
) -> Dict[str, Any]:
    """Build a deterministic DCK-06 JSON geometry snapshot from calibrated DCK-05 check_inv32()."""
    profile = replace(CLIENT_GOV_LAYOUT_PROFILE, target_slide_indices=target_slides)
    violations = check_inv32(prs, profile=profile)
    by_slide: Dict[int, List[str]] = defaultdict(list)
    for viol in violations:
        by_slide[_extract_slide_no(viol.message)].append(viol.message)

    per_slide: Dict[str, Dict[str, Any]] = {}
    for sidx in sorted(target_slides):
        if sidx > len(prs.slides):
            continue
        msgs = by_slide.get(sidx, [])
        counts = dict(sorted(Counter(classify_layout_violation(m) for m in msgs).items()))
        keys = sorted(set(_violation_key(m) for m in msgs))
        tables: List[Dict[str, Any]] = []
        for sh in prs.slides[sidx - 1].shapes:
            if sh.is_placeholder or not getattr(sh, "has_table", False) or not sh.has_table:
                continue
            _, y0, _, y1 = _rect(sh)
            est, _ = _table_estimate(sh, sidx, profile=profile)
            tables.append(
                {
                    "name": sh.name,
                    "y0": round(y0, 2),
                    "y1": round(y1, 2),
                    "est_y1": round(max(y1, y0 + est), 2),
                    "rows": len(sh.table.rows),
                    "cols": len(sh.table.columns),
                }
            )
        per_slide[str(sidx)] = {
            "violation_counts": counts,
            "violation_keys": keys,
            "tables": tables,
        }

    return {
        "fixture": fixture,
        "deck_type": deck_type,
        "variant": variant,
        "contract_type": contract_type,
        "profile": CLIENT_GOV_LAYOUT_PROFILE.name,
        "slide_count": len(prs.slides),
        "slide_width_in": round(prs.slide_width / 914400.0, 2),
        "slide_height_in": round(prs.slide_height / 914400.0, 2),
        "safe_bottom_in": CLIENT_GOV_LAYOUT_PROFILE.content_y1,
        "target_slide_indices": sorted(target_slides),
        "total_violations": len(violations),
        "per_slide": per_slide,
    }


def compare_layout_snapshot(expected: Dict[str, Any], actual: Dict[str, Any]) -> List[str]:
    """Return regression drift errors between a stored DCK-06 snapshot and a fresh one."""
    errors: List[str] = []
    for fld in ("slide_count", "slide_width_in", "slide_height_in", "profile"):
        if actual.get(fld) != expected.get(fld):
            errors.append(f"{fld} drifted: expected {expected.get(fld)!r}, got {actual.get(fld)!r}")

    safe_bottom = expected.get("safe_bottom_in", CLIENT_GOV_LAYOUT_PROFILE.content_y1)
    exp_slides = expected.get("per_slide", {})
    act_slides = actual.get("per_slide", {})

    for sidx, act_info in act_slides.items():
        exp_info = exp_slides.get(sidx)
        if exp_info is None:
            errors.append(f"Unexpected new target slide {sidx}")
            continue
        new_keys = sorted(set(act_info.get("violation_keys", [])) - set(exp_info.get("violation_keys", [])))
        if new_keys:
            errors.append(f"Slide {sidx} introduced new layout violation(s): {new_keys}")
        for cat, act_count in act_info.get("violation_counts", {}).items():
            exp_count = exp_info.get("violation_counts", {}).get(cat, 0)
            if act_count > exp_count:
                errors.append(
                    f"Slide {sidx} violation count increased for '{cat}': expected <= {exp_count}, got {act_count}"
                )
        exp_tables = {t["name"]: t for t in exp_info.get("tables", [])}
        for tbl in act_info.get("tables", []):
            est_y1 = tbl["est_y1"]
            if est_y1 > safe_bottom + 0.01:
                errors.append(
                    f"Slide {sidx} table '{tbl['name']}' est_y1={est_y1:.2f} exceeds safe_bottom={safe_bottom:.2f}"
                )
            exp_tbl = exp_tables.get(tbl["name"])
            if exp_tbl is not None and est_y1 > exp_tbl["est_y1"] + 0.05 and est_y1 > safe_bottom:
                errors.append(
                    f"Slide {sidx} table '{tbl['name']}' grew from {exp_tbl['est_y1']:.2f} to {est_y1:.2f}"
                )

    return errors


def _generate_deck(tmp_path: Path, fixture: str, deck_type: str, variant: str, contract_type: str):
    baseline = load_baseline(fixture).model_copy(deep=True)
    baseline.contract_type = contract_type
    baseline.charter.contract_type = contract_type
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    out_dir = tmp_path / f"{fixture}_{deck_type}_{variant}"
    if deck_type == "client":
        res = export_client_deck(baseline, out_dir, wb=wb)
        targets = get_client_deck_target_slides(res.model)
        return res, targets
    c_res = export_client_deck(baseline, out_dir / "_client_shared", wb=wb)
    res = export_governance_deck(
        baseline,
        out_dir,
        wb=wb,
        client_slide5=c_res.model.slide5,
        client_slide6=c_res.model.slide6,
    )
    targets = get_governance_deck_target_slides(res.model)
    return res, targets


def test_onboarding_default_profile_unchanged():
    assert ONBOARDING_LAYOUT_PROFILE.check_cover_custom1 is True
    assert ONBOARDING_LAYOUT_PROFILE.check_card_insets is True
    assert ONBOARDING_LAYOUT_PROFILE.check_overlaps is True
    assert ONBOARDING_LAYOUT_PROFILE.check_missing_font_size is True
    assert ONBOARDING_LAYOUT_PROFILE.skip_full_bleed_shapes is False
    assert ONBOARDING_LAYOUT_PROFILE.deliverables_table_slide == 3
    assert ONBOARDING_LAYOUT_PROFILE.slide_width_in == 13.33
    assert ONBOARDING_LAYOUT_PROFILE.slide_height_in == 7.50


def test_client_gov_profile_calibrated_for_10x562():
    assert CLIENT_GOV_LAYOUT_PROFILE.slide_width_in == 10.00
    assert CLIENT_GOV_LAYOUT_PROFILE.slide_height_in == 5.62
    assert CLIENT_GOV_LAYOUT_PROFILE.check_cover_custom1 is False
    assert CLIENT_GOV_LAYOUT_PROFILE.check_card_insets is False
    assert CLIENT_GOV_LAYOUT_PROFILE.deliverables_table_slide is None
    assert CLIENT_GOV_LAYOUT_PROFILE.skip_full_bleed_shapes is True


@pytest.mark.parametrize("fixture,deck_type,variant,contract_type", DCK06_CASES)
def test_dck05_calibrated_violations_drop_sharply_and_are_warning_only(
    tmp_path: Path,
    fixture: str,
    deck_type: str,
    variant: str,
    contract_type: str,
):
    res, targets = _generate_deck(tmp_path, fixture, deck_type, variant, contract_type)
    assert res.file_path.exists()

    prs = pptx.Presentation(str(res.file_path))
    raw_count = len(check_inv32(prs))
    cal_profile = replace(CLIENT_GOV_LAYOUT_PROFILE, target_slide_indices=targets)
    cal_violations = check_inv32(prs, profile=cal_profile)

    assert len(cal_violations) < raw_count * 0.15, (
        f"Expected sharp drop from uncalibrated {raw_count}, got {len(cal_violations)}"
    )
    if cal_violations:
        assert any(
            "DCK-05 layout/overflow warning(s)" in n
            for n in res.model.condensation_escalation_notes
        )


@pytest.mark.parametrize("fixture,deck_type,variant,contract_type", DCK06_CASES)
def test_dck06_layout_snapshot_matches_baseline(
    tmp_path: Path,
    fixture: str,
    deck_type: str,
    variant: str,
    contract_type: str,
):
    snap_path = SNAPSHOT_DIR / f"{fixture}_{deck_type}_{variant}.json"
    assert snap_path.exists(), f"Missing DCK-06 snapshot: {snap_path}"
    expected = json.loads(snap_path.read_text(encoding="utf-8"))

    res, targets = _generate_deck(tmp_path, fixture, deck_type, variant, contract_type)
    prs = pptx.Presentation(str(res.file_path))
    actual = build_layout_snapshot(
        prs,
        targets,
        fixture=fixture,
        deck_type=deck_type,
        variant=variant,
        contract_type=contract_type,
    )
    errors = compare_layout_snapshot(expected, actual)
    assert errors == [], f"DCK-06 layout drift for {snap_path.name}: {errors}"


def test_dck06_compare_catches_new_violation_table_overflow_and_slide_drift():
    baseline = {
        "profile": "client_gov_10x5.62",
        "slide_count": 19,
        "slide_width_in": 10.0,
        "slide_height_in": 5.62,
        "safe_bottom_in": 5.3,
        "per_slide": {
            "6": {
                "violation_counts": {"outside_content_area": 1},
                "violation_keys": ["outside_content_area:Rectangle 218"],
                "tables": [{"name": "Table 219", "y0": 1.75, "y1": 2.33, "est_y1": 3.3, "rows": 2, "cols": 2}],
            }
        },
    }
    drifted = {
        "profile": "client_gov_10x5.62",
        "slide_count": 20,
        "slide_width_in": 10.0,
        "slide_height_in": 5.62,
        "safe_bottom_in": 5.3,
        "per_slide": {
            "6": {
                "violation_counts": {"outside_content_area": 1, "text_overflow_estimate": 1},
                "violation_keys": [
                    "outside_content_area:Rectangle 218",
                    "text_overflow_estimate:NewBox",
                ],
                "tables": [{"name": "Table 219", "y0": 1.75, "y1": 2.33, "est_y1": 5.85, "rows": 2, "cols": 2}],
            }
        },
    }
    errs = compare_layout_snapshot(baseline, drifted)
    assert any("slide_count drifted" in e for e in errs)
    assert any("new layout violation" in e and "text_overflow_estimate:NewBox" in e for e in errs)
    assert any("exceeds safe_bottom" in e and "5.85" in e for e in errs)
