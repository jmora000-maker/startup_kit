"""Shared Streamlit UI helper for optional Google Drive native export (DEL-01).

Renders a collapsed-by-default expander alongside existing local download buttons on
both the Fact Review page and the Generate / Re-ingest page. Failures never raise or
interfere with the existing local download buttons.
"""

from dataclasses import dataclass
import logging
from typing import Callable, List

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DriveExportItem:
    label: str
    filename: str
    load_bytes: Callable[[], bytes]


def render_drive_export_controls(items: List[DriveExportItem], key_prefix: str) -> None:
    """Render an optional Google Drive native-format save panel for convertible Office files."""
    import streamlit as st
    from src.storage.drive_client import (
        extract_folder_id,
        format_drive_error,
        is_drive_convertible,
        upload_bytes_to_drive,
    )

    convertible = [item for item in items if is_drive_convertible(item.filename)]
    if not convertible:
        return

    saved_key = f"{key_prefix}::drive_saved_results"
    folder_key = f"{key_prefix}::drive_folder_id"

    with st.expander("Save to Google Drive (native Doc / Sheet / Slides)", expanded=False):
        st.caption(
            "Internal Toptal Workspace (`@toptal.com`) only. Enter the target folder ID or URL "
            "for each run — files are converted on upload to native Google Docs, Sheets, or Slides."
        )
        raw_folder = st.text_input(
            "Target Google Drive folder ID or URL",
            key=folder_key,
            placeholder="e.g. 1AbCdEfGhIjKlMnOpQrStUvWxYz or https://drive.google.com/drive/folders/...",
        )
        folder_id = extract_folder_id(raw_folder)

        saved_results = st.session_state.setdefault(saved_key, {})

        for item in convertible:
            btn_key = f"{key_prefix}::drive_save::{item.filename}"
            if st.button(f"Save {item.label} to Drive", key=btn_key):
                if not folder_id:
                    st.warning("Enter a target Google Drive folder ID or URL before saving.")
                else:
                    try:
                        file_bytes = item.load_bytes()
                        result = upload_bytes_to_drive(
                            file_bytes=file_bytes,
                            filename=item.filename,
                            folder_id=folder_id,
                        )
                        saved_results[item.filename] = {
                            "name": result.name,
                            "web_view_link": result.web_view_link,
                        }
                        st.session_state[saved_key] = saved_results
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Google Drive export failed for '%s' (folder='%s'): %s",
                            item.filename,
                            folder_id,
                            exc,
                        )
                        st.error(f"Could not save '{item.filename}' to Google Drive: {format_drive_error(exc)}")

            existing = saved_results.get(item.filename)
            if existing:
                link = existing.get("web_view_link", "")
                name = existing.get("name", item.filename)
                if link:
                    st.success(f"Saved **{name}** to Google Drive: [Open in Drive]({link})")
                else:
                    st.success(f"Saved **{name}** to Google Drive.")
