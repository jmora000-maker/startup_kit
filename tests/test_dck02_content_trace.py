"""Regression tests for DCK-02 non-numeric content-traceability checks on Client & Governance decks."""

import json
from datetime import date
from pathlib import Path

import pptx
import pytest

from src.generators.client_deck import check_client_deck_traceability, export_client_deck
from src.generators.client_deck.writer import chunk_workstreams_for_deliverables_table
from src.generators.governance_deck import check_governance_deck_traceability, export_governance_deck
from src.generators.pmo_workbook.builder import build_workbook_model
from tests.deck_bundle import load_baseline
from tests.test_invariants import FIXTURE_NAMES


def _copy_manifest(src_manifest: Path, dst_pptx: Path) -> Path:
    dst_manifest = dst_pptx.with_name(f"{dst_pptx.stem}.trace.json")
    dst_manifest.write_text(src_manifest.read_text(encoding="utf-8"), encoding="utf-8")
    return dst_manifest


# ---------------------------------------------------------------------------
# Clean-pass oracle matrix: all 6 fixtures x Project & Programmatic x both decks
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fixture_name", FIXTURE_NAMES)
@pytest.mark.parametrize("contract_type", ["Fixed Bid", "Programmatic"])
def test_dck02_oracle_fixtures_pass_clean(tmp_path: Path, fixture_name: str, contract_type: str):
    baseline = load_baseline(fixture_name).model_copy(update={"contract_type": contract_type})
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))

    client_res = export_client_deck(baseline, tmp_path / f"{fixture_name}_{contract_type}_c", wb=wb)
    assert check_client_deck_traceability(baseline, client_res.file_path, manifest_path=client_res.manifest_path) == []

    gov_res = export_governance_deck(baseline, tmp_path / f"{fixture_name}_{contract_type}_g", wb=wb)
    assert (
        check_governance_deck_traceability(
            gov_res.model,
            gov_res.file_path,
            baseline=baseline,
            wb=wb,
        )
        == []
    )


# ---------------------------------------------------------------------------
# (A) Manifest-to-baseline & manifest-to-PPTX checks
# ---------------------------------------------------------------------------

def test_dck02_a_manifest_dangling_field_and_missing_text_client(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    res = export_client_deck(baseline, tmp_path / "client_a", wb=wb)

    data = json.loads(res.manifest_path.read_text(encoding="utf-8"))
    # Inject a dangling baseline field reference
    data["entries"].append(
        {
            "slide": 5,
            "shape": "Shape;999",
            "element": "Ghost Field",
            "displayed_value": "Completely fabricated text absent from slide five",
            "traces": [
                {
                    "artifact": "Charter",
                    "locator": "Charter",
                    "key": "nonexistent_field",
                    "field": "nonexistent_field",
                }
            ],
        }
    )
    bad_manifest = tmp_path / "client_a" / "bad.trace.json"
    bad_manifest.write_text(json.dumps(data), encoding="utf-8")

    findings = check_client_deck_traceability(baseline, res.file_path, manifest_path=bad_manifest)
    msgs = [f.message for f in findings]
    assert any("dangling baseline reference" in m and "nonexistent_field" in m for m in msgs)
    assert any("displayed value missing from rendered slide" in m and "Ghost Field" in m for m in msgs)


def test_dck02_a_manifest_dangling_field_and_missing_text_governance(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    res = export_governance_deck(baseline, tmp_path / "gov_a", wb=wb)

    bad_pptx = res.file_path.with_name(f"{res.file_path.stem}_bad.pptx")
    bad_pptx.write_bytes(res.file_path.read_bytes())
    data = json.loads(res.manifest_path.read_text(encoding="utf-8"))
    data["entries"].append(
        {
            "slide": 13,
            "shape": "Shape;999",
            "element": "Ghost Gov Field",
            "displayed_value": "Fabricated governance statement never rendered",
            "traces": [
                {
                    "artifact": "Kit",
                    "locator": "Charter",
                    "key": "does_not_exist",
                    "field": "does_not_exist",
                }
            ],
        }
    )
    bad_manifest = bad_pptx.with_name(f"{bad_pptx.stem}.trace.json")
    bad_manifest.write_text(json.dumps(data), encoding="utf-8")

    errors = check_governance_deck_traceability(res.model, bad_pptx, baseline=baseline, wb=wb)
    assert any("dangling baseline reference" in e and "does_not_exist" in e for e in errors)
    assert any("displayed value missing from rendered slide" in e and "Ghost Gov Field" in e for e in errors)


# ---------------------------------------------------------------------------
# (B1) Deliverables / Focus slides: swapped or stale deliverable name
# ---------------------------------------------------------------------------

def test_dck02_b1_wrong_deliverable_name_caught_client_and_gov(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))

    # Client Deck Slide 6
    c_res = export_client_deck(baseline, tmp_path / "client_b1", wb=wb)
    c_prs = pptx.Presentation(str(c_res.file_path))
    replaced = False
    for sh in c_prs.slides[5].shapes:
        if sh.has_table:
            for row in sh.table.rows:
                for cell in row.cells:
                    if "DEL-01:" in cell.text:
                        cell.text = cell.text.replace(
                            baseline.deliverables[0].name,
                            "Completely Wrong Swapped Deliverable Name",
                        )
                        replaced = True
    assert replaced
    c_bad = c_res.file_path.with_name(f"{c_res.file_path.stem}_b1.pptx")
    c_mf = _copy_manifest(c_res.manifest_path, c_bad)
    c_prs.save(str(c_bad))

    c_findings = check_client_deck_traceability(baseline, c_bad, manifest_path=c_mf)
    assert any(f.invariant_id == "DCK-02" and "DEL-01" in f.message and "name mismatch" in f.message for f in c_findings)

    # Governance Deck Slide 15+ (index 14)
    g_res = export_governance_deck(baseline, tmp_path / "gov_b1", wb=wb)
    g_prs = pptx.Presentation(str(g_res.file_path))
    replaced_g = False
    for sh in g_prs.slides[14].shapes:
        if sh.has_table:
            for row in sh.table.rows:
                for cell in row.cells:
                    if "DEL-01:" in cell.text:
                        cell.text = cell.text.replace(
                            baseline.deliverables[0].name,
                            "Completely Wrong Governance Deliverable Name",
                        )
                        replaced_g = True
    assert replaced_g
    g_bad = g_res.file_path.with_name(f"{g_res.file_path.stem}_b1.pptx")
    _copy_manifest(g_res.manifest_path, g_bad)
    g_prs.save(str(g_bad))

    g_errors = check_governance_deck_traceability(g_res.model, g_bad, baseline=baseline, wb=wb)
    assert any("DEL-01" in e and "name mismatch" in e for e in g_errors)


# ---------------------------------------------------------------------------
# (B2) Acceptance Criteria table (Governance Project Slide 16+)
# ---------------------------------------------------------------------------

def test_dck02_b2_acceptance_criteria_table_mismatches_caught(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    res = export_governance_deck(baseline, tmp_path / "gov_b2", wb=wb)

    total_s14_pages = len(chunk_workstreams_for_deliverables_table(res.model.slide14.workstreams))
    ac_idx = 14 + total_s14_pages

    prs = pptx.Presentation(str(res.file_path))
    tbl = next(s.table for s in prs.slides[ac_idx].shapes if s.has_table)
    # Real Governance Acceptance Criteria table has 3 columns:
    # [0] = "DEL-xx\nName", [1] = Acceptance Criteria, [2] = Milestone Gate
    row = tbl.rows[1]
    del_id = row.cells[0].text.splitlines()[0].strip()
    row.cells[0].text = f"{del_id}\nStale Wrong Deliverable Name"
    row.cells[1].text = "Invented acceptance criterion not in baseline"
    row.cells[2].text = "M99"

    bad_pptx = res.file_path.with_name(f"{res.file_path.stem}_b2.pptx")
    _copy_manifest(res.manifest_path, bad_pptx)
    prs.save(str(bad_pptx))

    errors = check_governance_deck_traceability(res.model, bad_pptx, baseline=baseline, wb=wb)
    assert any("Acceptance Criteria deliverable" in e and "name mismatch" in e for e in errors)
    assert any("Acceptance Criteria mismatch" in e for e in errors)
    assert any("milestone gate mismatch" in e and "M99" in e for e in errors)


# ---------------------------------------------------------------------------
# (B3) Risk Register content (both decks) + Governance DCK-04 target_date check
# ---------------------------------------------------------------------------

def test_dck02_b3_risk_mitigation_and_gov_date_mismatch_caught(tmp_path: Path):
    baseline = load_baseline("arc_genomics")
    wb = build_workbook_model(baseline, start_date=date(2026, 10, 5))

    # Client Deck Slide 12: wrong mitigation text on real risk ID
    c_res = export_client_deck(baseline, tmp_path / "client_b3", wb=wb)
    c_prs = pptx.Presentation(str(c_res.file_path))
    tmpl_len = len(pptx.Presentation("templates/Project Kickoff Deck_TEMPLATE.pptx").slides)
    offset = max(0, len(c_prs.slides) - tmpl_len)
    c_tbl = next(s.table for s in c_prs.slides[11 + offset].shapes if s.has_table)
    c_tbl.rows[1].cells[2].text = "Wrong mitigation copied from another unrelated risk item"
    c_bad = c_res.file_path.with_name(f"{c_res.file_path.stem}_b3.pptx")
    c_mf = _copy_manifest(c_res.manifest_path, c_bad)
    c_prs.save(str(c_bad))

    c_findings = check_client_deck_traceability(baseline, c_bad, manifest_path=c_mf)
    assert any(f.invariant_id == "DCK-02" and "mitigation mismatch" in f.message for f in c_findings)

    # Governance Deck Risk Register: wrong mitigation + wrong target_date (DCK-04 now wired!)
    g_res = export_governance_deck(baseline, tmp_path / "gov_b3", wb=wb)
    g_prs = pptx.Presentation(str(g_res.file_path))
    total_s14_pages = len(chunk_workstreams_for_deliverables_table(g_res.model.slide14.workstreams))
    rows_s15 = g_res.model.slide15.rows
    max_per_page = len(rows_s15) if len(rows_s15) <= 7 else 4
    total_s15_pages = len([rows_s15[i : i + max_per_page] for i in range(0, len(rows_s15), max_per_page)]) if rows_s15 else 1
    risk_idx = 16 + total_s14_pages + total_s15_pages
    g_tbl = next(s.table for s in g_prs.slides[risk_idx].shapes if s.has_table)
    g_tbl.rows[1].cells[2].text = "Wrong mitigation text on governance deck risk row"
    g_tbl.rows[1].cells[3].text = "2099-12-31"

    g_bad = g_res.file_path.with_name(f"{g_res.file_path.stem}_b3.pptx")
    _copy_manifest(g_res.manifest_path, g_bad)
    g_prs.save(str(g_bad))

    g_errors = check_governance_deck_traceability(g_res.model, g_bad, baseline=baseline, wb=wb)
    assert any("mitigation mismatch" in e for e in g_errors)
    assert any("2099-12-31" in e for e in g_errors)


# ---------------------------------------------------------------------------
# (B4) Stakeholders / owners (Programmatic Gov Slide 14 + Client Slide 15)
# ---------------------------------------------------------------------------

def test_dck02_b4_unknown_stakeholder_and_owner_caught(tmp_path: Path):
    # Programmatic Governance Slide 14 Overview stakeholder table
    prog_baseline = load_baseline("arc_genomics").model_copy(update={"contract_type": "Programmatic"})
    wb = build_workbook_model(prog_baseline, start_date=date(2026, 10, 5))
    g_res = export_governance_deck(prog_baseline, tmp_path / "gov_b4", wb=wb)
    g_prs = pptx.Presentation(str(g_res.file_path))
    tables = [s.table for s in g_prs.slides[13].shapes if s.has_table]
    tables[1].rows[1].cells[1].text = "Jane Fabricated Person"
    g_bad = g_res.file_path.with_name(f"{g_res.file_path.stem}_b4.pptx")
    _copy_manifest(g_res.manifest_path, g_bad)
    g_prs.save(str(g_bad))

    g_errors = check_governance_deck_traceability(g_res.model, g_bad, baseline=prog_baseline, wb=wb)
    assert any("Jane Fabricated Person" in e and "not found in baseline.stakeholders" in e for e in g_errors)

    # Client Slide 15 Next Steps owner column
    baseline = load_baseline("arc_genomics")
    wb_proj = build_workbook_model(baseline, start_date=date(2026, 10, 5))
    c_res = export_client_deck(baseline, tmp_path / "client_b4", wb=wb_proj)
    c_prs = pptx.Presentation(str(c_res.file_path))
    tmpl_len = len(pptx.Presentation("templates/Project Kickoff Deck_TEMPLATE.pptx").slides)
    offset = max(0, len(c_prs.slides) - tmpl_len)
    c_tbl = next(s.table for s in c_prs.slides[14 + offset].shapes if s.has_table)
    c_tbl.rows[1].cells[0].text = "Bob Phantom Owner"
    c_bad = c_res.file_path.with_name(f"{c_res.file_path.stem}_b4.pptx")
    c_mf = _copy_manifest(c_res.manifest_path, c_bad)
    c_prs.save(str(c_bad))

    c_findings = check_client_deck_traceability(baseline, c_bad, manifest_path=c_mf)
    assert any(
        f.invariant_id == "DCK-02" and "Bob Phantom Owner" in f.message and "not found in baseline.stakeholders" in f.message
        for f in c_findings
    )
