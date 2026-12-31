"""Startup Kit Streamlit app entry point.

Run with: streamlit run src/review_ui/app.py

This is the one app entry point with two pages, selected from the sidebar:

- "Generate / Re-ingest" (HTL-17): the full second front end to the CLI -- upload, every CLI
  option, trigger a run, download results. All logic lives in src/review_ui/generate.py, which
  calls src/orchestrator.py's shared service layer (HTL-16); this file only renders.
- "Fact Review" (HTL-06, HTL-07; section 17 step 1): the standalone fact-review screen,
  unchanged, reading one recorded fixture baseline directly (read-only) and writing
  corrected_baseline.json and review_audit.json to review_ui_scratch/. All logic lives in
  src/review_ui/facts.py; this file only renders. This page does not yet route through the
  review_queue/state-machine plumbing (HTL-01 through HTL-05, HTL-13), which is later work.
"""

import logging
import os
import sys
from pathlib import Path
from typing import Any

_log_level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper()
_log_level = getattr(logging, _log_level_name, logging.INFO)
if not isinstance(_log_level, int):
    _log_level = logging.INFO
logging.basicConfig(
    level=_log_level,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import streamlit as st  # noqa: E402

from src.config import config
from src.generators.scope_baseline.models import ScopeBaselineCritiqueError  # noqa: E402
from src.review_storage import get_review_storage  # noqa: E402
from src.review_ui import artifact_status  # noqa: E402
from src.review_ui import drive_export  # noqa: E402
from src.review_ui import facts as review  # noqa: E402
from src.review_ui import generate as generate_page  # noqa: E402
from src.review_ui import manage_runs as manage_runs_page  # noqa: E402
from src.review_ui import state_persistence  # noqa: E402
from src.review_ui.constants import CONTRACT_TYPES, GOVERNANCE_TIERS, resolve_select_index  # noqa: E402
from src.version import __version__  # noqa: E402

logger = logging.getLogger(__name__)

DEMO_FIXTURE_LABEL = review.DEMO_FIXTURE_OPTION


_is_trace_file = artifact_status.is_trace_file


def _render_field(
    field: review.FactField,
    store_name: str,
    key_prefix: str,
    cat_defaults: Optional[Dict[str, str]] = None,
) -> None:
    st.markdown(f"**{field.label}**")
    if field.context:
        st.caption(field.context)
    st.text(f"Extracted value:  {field.value or '(empty)'}")
    if field.basis_label:
        st.text(f"Inferred categorization: {field.basis_label}")
    if field.self_describing:
        st.caption(field.source_text)
    else:
        st.text(f"Source quote:  {field.source_text}")
    if field.source_location:
        st.caption(f"Source location (not a quote): {field.source_location}")

    widget_key = f"{key_prefix}::edit::{field.key}"
    # Each field's current value is persisted (see state_persistence) the instant it changes, so an
    # edit survives switching away to the other page and back, even before "Save review" is clicked.
    current = state_persistence.persisted_value(store_name, field.key, field.value)
    on_change = lambda fk=field.key, wk=widget_key: state_persistence.sync_to_store(store_name, wk, fk)  # noqa: E731

    if field.key == "project_identity.governance_tier" and field.value in GOVERNANCE_TIERS:
        index = resolve_select_index(current, GOVERNANCE_TIERS, field.value)
        st.selectbox("Your value", GOVERNANCE_TIERS, index=index, key=widget_key, on_change=on_change)
    elif field.key == "project_identity.contract_type":
        # Item 4: contract type is now a shared, closed-set dropdown (see
        # src/review_ui/constants.py) instead of free text, identical to the Generate tab's own
        # contract-type field below. An extracted value outside the known set (e.g. blank, or a
        # SOW phrasing the extractor didn't normalize) falls back to displaying the field's own
        # original extracted value's index if recognized, else the first option.
        index = resolve_select_index(current, CONTRACT_TYPES, field.value)
        st.selectbox("Your value", CONTRACT_TYPES, index=index, key=widget_key, on_change=on_change)
    elif field.self_describing:
        st.text_area("Your value", value=current, key=widget_key, on_change=on_change)
    else:
        if field.key in ("project_identity.project_name", "project_identity.client_name"):
            defaults = cat_defaults or {}
            proj_default = defaults.get(
                "project_identity.project_name",
                field.value if field.key == "project_identity.project_name" else "",
            )
            client_default = defaults.get(
                "project_identity.client_name",
                field.value if field.key == "project_identity.client_name" else "",
            )
            proj_cur = state_persistence.persisted_value(
                store_name, "project_identity.project_name", proj_default
            )
            client_cur = state_persistence.persisted_value(
                store_name, "project_identity.client_name", client_default
            )
            comb_len = len((proj_cur or "").strip()) + len((client_cur or "").strip())
            if comb_len > 60:
                st.caption(
                    f"⚠️ Combined Client & Project Name length ({comb_len} chars) exceeds 60 characters and risks Slide 1 title overflow. "
                    "Consider shortening one or both names."
                )
        st.text_input("Your value", value=current, key=widget_key, on_change=on_change)


def _render_fact_review_page() -> None:
    st.title("Pre-Generation Fact Review")

    flash_success = st.session_state.pop("fact_review_flash_success", None)
    if flash_success:
        st.success(flash_success)

    storage = get_review_storage()
    all_runs = storage.list_runs(include_archived=False)
    runs = [r for r in all_runs if r.state in ("pending_review", "approved", "generated")]
    runs.sort(key=lambda r: (r.state != "pending_review", r.state != "approved", -r.created_at.timestamp()))

    # Defensive safeguard: clear any stuck is_generating flags if the run is not approved
    approved_run_ids = {r.run_id for r in runs if r.state == "approved"}
    for k in list(st.session_state.keys()):
        if k.startswith("fact_review::") and k.endswith("::is_generating"):
            parts = k.split("::")
            if len(parts) == 3 and parts[1] not in approved_run_ids:
                st.session_state[k] = False

    # Build run selection options: active runs first, followed by the demo fixture if available and local
    show_demo_fixture = (
        config.review_storage_backend not in ("gcp", "firestore")
        and review.FIXTURE_BASELINE_PATH.exists()
    )
    options = [r.run_id for r in runs]
    if show_demo_fixture:
        options.append(DEMO_FIXTURE_LABEL)

    if not options:
        st.info("No runs available for review.")
        return

    label_map = {
        r.run_id: f"{r.project_name or r.run_id} ({r.run_id})"
        if r.state == "pending_review"
        else f"{r.project_name or r.run_id} ({r.run_id}) [{r.state}]"
        for r in runs
    }
    if show_demo_fixture:
        label_map[DEMO_FIXTURE_LABEL] = DEMO_FIXTURE_LABEL

    def _canonical_run_id(val: Any) -> str:
        if not val:
            return ""
        val_str = str(val).strip()
        if val_str in options:
            return val_str
        for r_id, lbl in label_map.items():
            if val_str == lbl:
                return r_id
        for opt in options:
            if f"({opt})" in val_str:
                return opt
        return val_str

    default_run_id = options[0] if options else ""
    current_selected = _canonical_run_id(
        state_persistence.persisted_value("fact_review_page", "selected_run_id", default_run_id)
    )
    select_index = resolve_select_index(current_selected, options, default_run_id)

    def _on_run_selector_change():
        widget_val = st.session_state.get("fact_review_run_selector")
        canonical_val = _canonical_run_id(widget_val)
        state_persistence.get_store("fact_review_page")["selected_run_id"] = canonical_val

    selected_run_id = st.selectbox(
        "Select run to review",
        options=options,
        index=select_index,
        format_func=lambda x: label_map.get(x, x),
        key="fact_review_run_selector",
        on_change=_on_run_selector_change,
    )
    selected_run_id = _canonical_run_id(selected_run_id)
    state_persistence.get_store("fact_review_page")["selected_run_id"] = selected_run_id

    if not selected_run_id:
        return

    is_fixture = selected_run_id == DEMO_FIXTURE_LABEL
    if is_fixture:
        baseline = review.load_run_baseline(DEMO_FIXTURE_LABEL)
        if baseline is None:
            st.info("The demo fixture is only available in local development environments.")
            return
        categories = review.build_fact_categories(baseline)
        st.caption("Reviewing sample project baseline (read-only demo mode).")
    else:
        run = storage.get_run(selected_run_id)
        baseline = review.load_run_baseline(selected_run_id, storage=storage)
        categories = review.build_fact_categories(baseline)
        state_display = {
            "pending_review": "Pending Review",
            "approved": "Approved (Ready to Generate)",
            "generated": "Completed",
        }.get(run.state, run.state)
        st.caption(f"Project Run ID: `{selected_run_id}` | Status: **{state_display}**")

    generate_page._render_admin_gate(
        "fact_review",
        caption_unlocked="Unlocked: Diagnostic trace files are available for download below.",
        caption_locked="Standard review controls are shown below. Enter administrator passphrase to unlock diagnostic trace files and developer tools.",
    )

    st.subheader(baseline.project_name)

    if not is_fixture and getattr(run, "escalation_notes", None):
        notes_md = "\n".join(f"- {note}" for note in run.escalation_notes)
        st.warning(f"Resolver escalation notes (review required):\n{notes_md}")

    # NOTE (regression fix, see INVESTIGATE 1): this screen used to render every field inside a
    # single st.form, whose widgets only commit their edited value to st.session_state when the
    # form's own submit button is pressed. Since the HTL-17 two-page router conditionally mounts
    # only one page's widgets at a time, navigating to the other page and back unmounts this form
    # entirely -- and Streamlit clears a widget's own st.session_state entry the moment it isn't
    # rendered, so the not-yet-submitted edit is lost even for a plain (non-form) widget. Each
    # field's value is now mirrored into state_persistence's own store on every change (see
    # _render_field), and it's that persisted store -- not the widgets' own session_state keys --
    # that Save reads from, so an edit survives switching pages before "Save review" is clicked.
    store_name = f"fact_review::{selected_run_id}"
    key_prefix = f"fact_review::{selected_run_id}"

    for cat in categories:
        with st.expander(cat.title, expanded=False):
            if cat.note:
                st.info(cat.note)
            cat_field_defaults = {f.key: f.value for f in cat.fields}
            if cat.key == "project_identity":
                proj_cur = state_persistence.persisted_value(
                    store_name,
                    "project_identity.project_name",
                    cat_field_defaults.get("project_identity.project_name", baseline.project_name or ""),
                )
                client_cur = state_persistence.persisted_value(
                    store_name,
                    "project_identity.client_name",
                    cat_field_defaults.get(
                        "project_identity.client_name",
                        (baseline.charter.client_name if baseline.charter else "") or "",
                    ),
                )
                comb_len = len((proj_cur or "").strip()) + len((client_cur or "").strip())
                if comb_len > 60:
                    st.warning(
                        f"Slide 1 title length notice: Combined Client Name and Project Name length ({comb_len} chars) "
                        "exceeds 60 characters and risks Slide 1 title wrapping or overflow in kickoff presentations. "
                        "Consider shortening the Project Name or Client Name using the fields below."
                    )
            for field in cat.fields:
                with st.container(border=True):
                    _render_field(
                        field,
                        store_name=store_name,
                        key_prefix=key_prefix,
                        cat_defaults=cat_field_defaults if cat.key == "project_identity" else None,
                    )
            note_field_key = f"note::{cat.key}"
            note_widget_key = f"{key_prefix}::note::{cat.key}"
            note_current = state_persistence.persisted_value(store_name, note_field_key, "")
            note_on_change = lambda nk=note_field_key, wk=note_widget_key: state_persistence.sync_to_store(  # noqa: E731
                store_name, wk, nk
            )
            st.text_input(
                "Reviewer note for this category (optional)",
                value=note_current,
                key=note_widget_key,
                on_change=note_on_change,
            )

    saved = False
    approved = False
    generate_clicked = False
    blocking_errors = []

    is_generating = (
        st.session_state.get(f"fact_review::{selected_run_id}::is_generating", False)
        if not is_fixture
        else False
    )

    if is_fixture:
        saved = st.button("Save review", key="fact_review_save_button", type="primary")
    elif run.state == "approved":
        if getattr(run, "generation_started_at", None) and not is_generating:
            formatted_time = run.generation_started_at.strftime("%Y-%m-%d %H:%M:%S")
            st.warning(
                f"A previous document generation attempt for run '{selected_run_id}' was started at "
                f"{formatted_time} UTC but did not complete (it may have been interrupted or timed out). "
                f"You can safely retry generation by clicking 'Generate documents' below."
            )
        if not generate_page.is_generation_session_unlocked():
            with st.expander("Generation access", expanded=False):
                st.caption("Enter generation passphrase to proceed with document generation.")
                entered = st.text_input(
                    "Generation passphrase",
                    type="password",
                    key=f"fact_review_{selected_run_id}_gen_passphrase_input",
                )
                if st.button("Unlock generation", key=f"fact_review_{selected_run_id}_gen_unlock_button", type="primary"):
                    if generate_page.is_generation_unlocked(entered, config.generation_passphrase):
                        generate_page.unlock_generation_session()
                        st.rerun()
                    else:
                        st.error("Incorrect generation passphrase.")
        else:
            generate_clicked = st.button(
                "Generate documents",
                key="fact_review_generate_button",
                disabled=is_generating,
                type="primary",
            )
    elif run.state == "pending_review":
        blocking_errors = review.get_blocking_validation_errors(run.validation_report)
        if blocking_errors:
            st.error(
                "Approval blocked: this run has open error-severity validation finding(s) that must be resolved:\n"
                + "\n".join(f"- {err}" for err in blocking_errors)
            )
        col1, col2 = st.columns(2)
        with col1:
            saved = st.button("Save review", key="fact_review_save_button", type="primary")
        with col2:
            approved = st.button(
                "Approve",
                key="fact_review_approve_button",
                disabled=bool(blocking_errors),
                type="primary",
            )
    elif run.state == "generated":
        st.info(f"Run {selected_run_id} has been generated.")

    if saved:
        store = state_persistence.get_store(store_name)
        submitted = {f.key: store.get(f.key, f.value) for cat in categories for f in cat.fields}
        notes = {cat.key: store.get(f"note::{cat.key}", "") for cat in categories}
        try:
            if is_fixture:
                audit, baseline_path, audit_path = review.review_and_save(baseline, categories, submitted, notes)
                st.success(f"Saved {baseline_path.name} and {audit_path.name} to {audit_path.parent}")
            else:
                audit, corrected = review.save_run_review(
                    selected_run_id, baseline, categories, submitted, notes, storage=storage
                )
                st.success(f"Saved review for run {selected_run_id} to review storage.")
        except ValueError as exc:
            st.error(str(exc))
            return
        st.json(audit)

    if approved:
        if blocking_errors:
            st.error(
                f"Cannot approve run {selected_run_id}: open validation error(s):\n"
                + "\n".join(f"- {err}" for err in blocking_errors)
            )
        else:
            try:
                storage.update_status(selected_run_id, "approved", if_state="pending_review")
                st.session_state["fact_review_flash_success"] = f"Run {selected_run_id} approved successfully."
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))

    if generate_clicked:
        st.session_state[f"fact_review::{selected_run_id}::is_generating"] = True
        st.rerun()

    if is_generating and not is_fixture and run.state == "approved":
        gen_success = False
        with st.status("Starting...", expanded=True) as status_box:
            last_stage = [None]
            status_updater = generate_page.StageStatusUpdater(status_box, last_stage)
            artifact_placeholder = st.empty()
            live_artifacts = {}

            def _on_artifact_update(artifact_key: str, state: Any) -> None:
                live_artifacts[artifact_key] = state
                artifact_status.render_live_artifact_statuses(live_artifacts, artifact_placeholder)

            try:
                references, run_result = review.generate_approved_run(
                    selected_run_id,
                    storage=storage,
                    on_progress=status_updater.update,
                    on_artifact_update=_on_artifact_update,
                )
                st.session_state[f"fact_review::{selected_run_id}::generated_references"] = references
                result_artifacts = getattr(run_result, "artifacts", None) or {}
                failed_keys = [
                    k for k, v in result_artifacts.items()
                    if (v.get("status") if isinstance(v, dict) else getattr(v, "status", None)) == "failed"
                ]
                blocked_keys = [
                    k for k, v in result_artifacts.items()
                    if (v.get("status") if isinstance(v, dict) else getattr(v, "status", None)) == "blocked"
                ]
                if failed_keys or blocked_keys:
                    status_updater.complete("Done (with issues)")
                    st.session_state["fact_review_flash_success"] = (
                        f"Run {selected_run_id} finished with issues "
                        f"(failed: {', '.join(failed_keys) or 'none'}; blocked: {', '.join(blocked_keys) or 'none'})."
                    )
                else:
                    status_updater.complete("Done")
                    st.session_state["fact_review_flash_success"] = f"Run {selected_run_id} documents generated successfully."
                gen_success = True
            except ScopeBaselineCritiqueError as exc:
                status_box.update(label="Generation blocked", state="error")
                logger.warning(
                    "Scope Baseline self-critique blocked run %s (%d attempt(s)): %s",
                    selected_run_id,
                    exc.attempts,
                    "; ".join(exc.escalation_notes),
                )
                st.error(review.format_scope_baseline_critique_error(exc))
            except Exception as exc:  # noqa: BLE001
                status_box.update(label="Generation failed", state="error")
                st.error(str(exc))
            finally:
                st.session_state[f"fact_review::{selected_run_id}::is_generating"] = False
        if gen_success:
            st.rerun()

    # Render per-artifact status, notes, risk flags, and download cards (ARCH-02)
    run_artifacts = None if is_fixture else getattr(run, "artifacts", None)
    generated_references = st.session_state.get(f"fact_review::{selected_run_id}::generated_references")
    if not is_fixture and not generated_references and run.state == "generated":
        if hasattr(storage, "list_generated_files"):
            generated_references = storage.list_generated_files(selected_run_id)
        elif hasattr(storage, "_run_dir"):
            run_dir = storage._run_dir(selected_run_id)
            if run_dir and run_dir.exists():
                existing_files = [
                    p for p in run_dir.iterdir()
                    if p.is_file() and p.name not in ("baseline.json", "status.json", "validation_report.json", "review_audit.json")
                ]
                if existing_files:
                    generated_references = {p.name: str(p) for p in existing_files}

    artifact_cards = (
        artifact_status.normalize_artifacts(run_artifacts)
        if run_artifacts
        else (artifact_status.artifacts_from_generated_files(generated_references) if generated_references else {})
    )

    if artifact_cards:
        admin_unlocked = bool(st.session_state.get("fact_review_admin_unlocked", False))

        def _load_artifact_bytes(clean_filename: str, ref_path_str: str) -> bytes:
            if is_fixture:
                return Path(ref_path_str).read_bytes()
            return storage.get_file_bytes(selected_run_id, ref_path_str)

        drive_items = artifact_status.render_artifact_cards(
            artifact_cards,
            key_prefix=f"fact_review::{selected_run_id}",
            load_bytes=_load_artifact_bytes,
            admin_unlocked=admin_unlocked,
            show_skipped=False,
        )
        if drive_items:
            drive_export.render_drive_export_controls(
                drive_items,
                key_prefix=f"fact_review::{selected_run_id}",
            )


def main() -> None:
    st.set_page_config(page_title="Generate a Startup Kit", layout="wide")
    page = st.sidebar.radio(
        "Page",
        ["Generate / Re-ingest", "Fact Review", "Manage Runs"],
        key="app_page_selector",
    )
    st.sidebar.caption(f"v{__version__}")
    if page == "Generate / Re-ingest":
        generate_page.render()
    elif page == "Fact Review":
        _render_fact_review_page()
    elif page == "Manage Runs":
        manage_runs_page.render()


main()
