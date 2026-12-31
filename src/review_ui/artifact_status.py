"""Shared per-artifact status, notes, risk flag, and download card renderer (ARCH-02)."""

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.core.models import ARTIFACT_KEYS, ArtifactState
from src.core.outputs import RunResult
from src.review_ui import drive_export
from src.review_ui.facts import label_for_generated_file

logger = logging.getLogger(__name__)

ARTIFACT_DISPLAY_NAMES: Dict[str, str] = {
    "scope_baseline": "Scope Baseline",
    "schedule": "Schedule / Delivery Workbook",
    "raid_log": "RAID Log",
    "deck": "Kickoff Decks",
    "kit": "Startup Kit",
}

_STATUS_BADGES: Dict[str, str] = {
    "pending": "PENDING",
    "running": "RUNNING",
    "complete": "COMPLETE",
    "blocked": "BLOCKED",
    "failed": "FAILED",
    "skipped": "SKIPPED",
}


def is_trace_file(filename: str) -> bool:
    """HTL-86: Identify per-deck trace manifest files that should only be downloadable when unlocked."""
    clean = Path(filename).name
    return (
        clean.endswith(".trace.json")
        or clean.endswith("_trace.json")
        or clean.endswith("_Deck_Trace_Manifest.json")
    )


def artifact_key_for_filename(filename: str) -> str:
    """Map a generated filename to its canonical ARCH-02 artifact key."""
    clean = Path(filename).name
    if "_Scope_Baseline_" in clean and clean.endswith(".docx"):
        return "scope_baseline"
    if clean.endswith("_Project_Delivery_Workbook.xlsx"):
        return "schedule"
    if (
        clean.endswith("_PS_Governance_Kickoff.pptx")
        or clean.endswith("_Talent_Onboarding_Deck.pptx")
        or clean.endswith("_Client_Kickoff_Deck.pptx")
        or is_trace_file(clean)
    ):
        return "deck"
    if clean.endswith("_Startup_Kit.docx") or clean.endswith("_Startup_Readiness_Checklist.docx"):
        return "kit"
    return "kit"


def normalize_artifacts(raw: Optional[Dict[str, Any]]) -> Dict[str, ArtifactState]:
    """Convert raw dict/model artifact state entries into validated ArtifactState objects."""
    result: Dict[str, ArtifactState] = {}
    if not raw:
        return result
    for key, val in raw.items():
        if isinstance(val, ArtifactState):
            result[key] = val
        elif isinstance(val, dict):
            result[key] = ArtifactState.model_validate(val)
    return result


def artifacts_from_generated_files(generated_files: Dict[str, str]) -> Dict[str, ArtifactState]:
    """Build backwards-compatible ArtifactState cards for legacy runs that only have flat files."""
    grouped: Dict[str, Dict[str, str]] = {}
    for filename, ref in generated_files.items():
        key = artifact_key_for_filename(filename)
        grouped.setdefault(key, {})[Path(filename).name] = ref
    return {
        key: ArtifactState(status="complete", files=files)
        for key, files in grouped.items()
    }


def artifacts_from_run_result(run_result: RunResult) -> Dict[str, ArtifactState]:
    """Return per-artifact state from RunResult, falling back to flat path fields if empty."""
    if run_result.artifacts:
        return normalize_artifacts(run_result.artifacts)

    grouped: Dict[str, Dict[str, str]] = {}
    if run_result.kit_path:
        grouped.setdefault("kit", {})[run_result.kit_path.name] = str(run_result.kit_path)
    if run_result.checklist_path:
        grouped.setdefault("kit", {})[run_result.checklist_path.name] = str(run_result.checklist_path)
    if run_result.workbook is not None:
        grouped.setdefault("schedule", {})[run_result.workbook.file_path.name] = str(run_result.workbook.file_path)
    if run_result.slides is not None:
        grouped.setdefault("deck", {})[run_result.slides.file_path.name] = str(run_result.slides.file_path)
        grouped.setdefault("deck", {})[run_result.slides.manifest_path.name] = str(run_result.slides.manifest_path)
    if run_result.client_deck is not None:
        grouped.setdefault("deck", {})[run_result.client_deck.file_path.name] = str(run_result.client_deck.file_path)
        grouped.setdefault("deck", {})[run_result.client_deck.manifest_path.name] = str(run_result.client_deck.manifest_path)
    elif run_result.client_deck_path:
        grouped.setdefault("deck", {})[run_result.client_deck_path.name] = str(run_result.client_deck_path)
    if run_result.scope_baseline is not None:
        grouped.setdefault("scope_baseline", {})[run_result.scope_baseline.file_path.name] = str(run_result.scope_baseline.file_path)
    elif run_result.scope_baseline_path:
        grouped.setdefault("scope_baseline", {})[run_result.scope_baseline_path.name] = str(run_result.scope_baseline_path)

    return {
        key: ArtifactState(status="complete", files=files)
        for key, files in grouped.items()
    }


def ordered_artifact_keys(artifacts: Dict[str, ArtifactState]) -> List[str]:
    """Return artifact keys in canonical pipeline order, followed by any extra keys (e.g. 'kit')."""
    ordered = [k for k in ARTIFACT_KEYS if k in artifacts]
    extras = [k for k in artifacts if k not in ARTIFACT_KEYS]
    return ordered + extras


def render_live_artifact_statuses(
    artifacts: Dict[str, Any],
    container: Any,
) -> None:
    """Render live per-artifact status rows into a placeholder container without download buttons."""
    normalized = normalize_artifacts(artifacts)
    keys = ordered_artifact_keys(normalized)
    if not keys:
        return

    import streamlit as st

    with container.container() as body:
        target = body if body is not None else st
        for artifact_key in keys:
            state = normalized[artifact_key]
            display_name = ARTIFACT_DISPLAY_NAMES.get(
                artifact_key, artifact_key.replace("_", " ").title()
            )
            badge = _STATUS_BADGES.get(state.status, state.status.upper())
            target.markdown(f"- **{display_name}** — `{badge}`")


def render_artifact_cards(
    artifacts: Dict[str, ArtifactState],
    *,
    key_prefix: str,
    load_bytes: Callable[[str, str], bytes],
    admin_unlocked: bool = False,
    show_skipped: bool = False,
) -> List[drive_export.DriveExportItem]:
    """Render one bordered card per artifact with status badge, risk flag, notes, and downloads."""
    import streamlit as st

    drive_items: List[drive_export.DriveExportItem] = []
    keys = ordered_artifact_keys(artifacts)
    if not keys:
        return drive_items

    st.caption("Download generated files (each button saves the named file via your browser's own download)")
    for artifact_key in keys:
        state = artifacts[artifact_key]
        if state.status == "skipped" and not show_skipped and not state.files:
            continue

        display_name = ARTIFACT_DISPLAY_NAMES.get(artifact_key, artifact_key.replace("_", " ").title())
        badge = _STATUS_BADGES.get(state.status, state.status.upper())

        with st.container(border=True):
            header_cols = st.columns([4, 1])
            with header_cols[0]:
                st.markdown(f"**{display_name}**")
            with header_cols[1]:
                st.markdown(f"`{badge}`")

            if state.risk_flag:
                st.caption(f"Risk flag: `{state.risk_flag}`")

            for note in state.notes:
                if state.status == "failed":
                    st.error(note)
                elif state.status == "blocked":
                    st.warning(note)
                else:
                    st.info(note)

            visible_files = {
                fn: ref
                for fn, ref in state.files.items()
                if admin_unlocked or not is_trace_file(fn)
            }
            for filename, ref_str in visible_files.items():
                clean_filename = Path(filename).name
                try:
                    file_bytes = load_bytes(clean_filename, ref_str)
                except Exception as exc:  # noqa: BLE001
                    file_bytes = None
                    logger.warning("Could not load '%s' for '%s': %s", clean_filename, key_prefix, exc)
                    st.warning(f"Could not load '{clean_filename}' for download: {exc}")

                if file_bytes is not None:
                    label = label_for_generated_file(clean_filename)
                    st.download_button(
                        label=f"Download {label}: {clean_filename}",
                        data=file_bytes,
                        file_name=clean_filename,
                        mime="application/octet-stream",
                        key=f"download::{key_prefix}::{artifact_key}::{clean_filename}",
                    )
                    drive_items.append(
                        drive_export.DriveExportItem(
                            label=label,
                            filename=clean_filename,
                            load_bytes=lambda b=file_bytes: b,
                        )
                    )

    return drive_items
