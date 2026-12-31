"""HTL-17: Streamlit front end widening the app from "list and review runs" into a complete
second front end matching the CLI's surface -- upload a SOW (or an existing Kit for
re-ingestion), set every CLI option, trigger a run, and download the generated files.

All real logic (ingestion, extraction, validation, document generation, re-ingestion) is called
through src/orchestrator.py's shared service layer (HTL-16); nothing here duplicates it. This
step does not build the review_queue/state-machine plumbing (HTL-01 through HTL-05, HTL-13): a
submitted run always goes straight through to generated output, the same as a normal
(non---review) CLI invocation does today.

HTL-27: every user sees the upload, dates, governance tier, contract type, the three named
roles, and output selection. LLM provider/model, the mock toggle, and the llm-cache mode sit
behind a collapsed, passphrase-locked "Advanced (admin)" section, closed by default. Until it is
unlocked with the correct passphrase, a run always uses fixed, safe defaults: the server's
configured real provider/model, mock off, cache off -- never whatever an invisible/inert widget
might otherwise hold.

This module is deliberately split into plain, pure functions (validation, role resolution,
admin-gate checking, download-target collection, client construction) and a thin `render()` that
only calls Streamlit widgets -- the pure functions are covered by tests/test_streamlit_app.py;
the widget code itself is only smoke-tested (per HTL-17's own Test column).
"""

import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.agentic.resolver import build_resolver_retry_hook
from src.config import config
from src.core.outputs import OutputSelection, RunResult
from src.generators.scope_baseline.models import ScopeBaselineCritiqueError
from src.orchestrator import (
    StartupKitController,
    build_llm_client,
    parse_start_date,
    resolve_role_for_reingest,
)
from src.review_ui import drive_export
from src.review_ui import facts as review_facts
from src.review_ui import state_persistence
from src.review_ui.constants import (
    CONTRACT_TYPES,
    GOVERNANCE_TIERS,
    MODEL_OPTIONS_BY_PROVIDER,
    PROVIDER_DEFAULT_MODEL_LABEL,
    resolve_select_index,
)

LLM_PROVIDERS = ["anthropic", "openai"]
# HTL-22: the app exposes only "off" and "replay" -- "record" writes into the curated
# test-fixture corpus and stays CLI/developer-only.
LLM_CACHE_MODES_IN_APP = ["off", "replay"]
ROLE_PLACEHOLDER = "[UNASSIGNED - TO BE CONFIRMED]"


def validate_start_date_text(start_date_text: str) -> Optional[str]:
    """HTL-17 Group 1 (C-2 reuse): validates a form field's raw start-date text using the same
    shared parse_start_date helper the CLI uses. Returns an error message, or None if valid."""
    if not start_date_text:
        return None
    try:
        parse_start_date(start_date_text)
    except ValueError:
        return f"Invalid start date '{start_date_text}'. Please use YYYY-MM-DD format."
    return None


def validate_output_selection(
    outputs: Optional[OutputSelection] = None,
    kit: Optional[bool] = None,
    workbook: Optional[bool] = None,
    slides: Optional[bool] = None,
    client_deck: Optional[bool] = None,
    scope_baseline: Optional[bool] = None,
) -> Optional[str]:
    """HTL-47 / OUT-14: validates that at least one output deliverable is selected. Returns an error message, or None if valid."""
    if outputs is not None:
        selected = bool(outputs.kit or outputs.workbook or outputs.slides or outputs.client_deck or outputs.scope_baseline)
    elif kit is not None or workbook is not None or slides is not None or client_deck is not None or scope_baseline is not None:
        selected = bool(kit or workbook or slides or client_deck or scope_baseline)
    else:
        selected = True
    if not selected:
        return "Select at least one output deliverable (Startup Kit, Delivery Workbook, Scope Baseline, or PS Governance Kickoff) before generating."
    return None


def validate_generate_inputs(
    sow_file_names: Sequence[str],
    start_date_text: str = "",
    supporting_file_names: Optional[Sequence[str]] = None,
    outputs: Optional[OutputSelection] = None,
    kit: Optional[bool] = None,
    workbook: Optional[bool] = None,
    slides: Optional[bool] = None,
    client_deck: Optional[bool] = None,
    scope_baseline: Optional[bool] = None,
) -> Optional[str]:
    """Pure validation for the "Generate" form. Requires at least one SOW file."""
    if not sow_file_names:
        return "Please upload at least one Statement of Work (SOW) document (PDF, DOCX, PPTX, TXT, or MD)."
    date_err = validate_start_date_text(start_date_text)
    if date_err:
        return date_err
    return validate_output_selection(outputs=outputs, kit=kit, workbook=workbook, slides=slides, client_deck=client_deck, scope_baseline=scope_baseline)


def validate_reingest_inputs(
    uploaded_file_name: Optional[str],
    start_date_text: str,
    outputs: Optional[OutputSelection] = None,
    kit: Optional[bool] = None,
    workbook: Optional[bool] = None,
    slides: Optional[bool] = None,
    client_deck: Optional[bool] = None,
    scope_baseline: Optional[bool] = None,
) -> Optional[str]:
    """Pure validation for the "Re-ingest" form. Returns an error message, or None if valid."""
    if not uploaded_file_name:
        return "Please upload an existing *_Startup_Kit.docx file to re-ingest."
    date_err = validate_start_date_text(start_date_text)
    if date_err:
        return date_err
    return validate_output_selection(outputs=outputs, kit=kit, workbook=workbook, slides=slides, client_deck=client_deck, scope_baseline=scope_baseline)


def resolve_app_role(field_value: str) -> Optional[str]:
    """HTL-25: a blank text field on re-ingestion means "no override supplied for this run" --
    the existing baseline value is left untouched. The app has no interactive/non-interactive
    distinction to model (HTL-25/U-7), so this always calls the shared
    resolve_role_for_reingest with interactive=False: a filled field is applied, a blank one is
    not, and nothing ever carries a name over from a different run.
    """
    cleaned = field_value.strip() if field_value else ""
    flag_value = cleaned if cleaned else None
    return resolve_role_for_reingest(flag_value, cleaned, interactive=False)


@dataclass(frozen=True)
class DownloadTarget:
    label: str
    path: Path


def collect_download_targets(run_result: RunResult) -> List[DownloadTarget]:
    """HTL-24: builds the app's own download-button list straight from RunResult's structured
    path fields, instead of parsing the CLI's formatted summary text."""
    targets: List[DownloadTarget] = []
    if run_result.kit_path:
        targets.append(DownloadTarget("Startup Kit (.docx)", run_result.kit_path))
    if run_result.checklist_path:
        targets.append(DownloadTarget("Startup Readiness Checklist (.docx)", run_result.checklist_path))
    if run_result.workbook is not None:
        targets.append(DownloadTarget("Project Delivery Workbook (.xlsx)", run_result.workbook.file_path))
    if run_result.slides is not None:
        is_gov = "Governance" in str(run_result.slides.file_path) or not str(run_result.slides.file_path).endswith("_Talent_Onboarding_Deck.pptx")
        deck_label = "PS Governance Kickoff (.pptx)" if is_gov else "Talent Onboarding Deck (.pptx)"
        manifest_label = "PS Governance Kickoff Trace Manifest (.json)" if is_gov else "Deck Trace Manifest (.json)"
        targets.append(DownloadTarget(deck_label, run_result.slides.file_path))
        targets.append(DownloadTarget(manifest_label, run_result.slides.manifest_path))
    if run_result.client_deck is not None:
        targets.append(DownloadTarget("Client Kickoff Deck (.pptx)", run_result.client_deck.file_path))
        targets.append(DownloadTarget("Client Deck Trace Manifest (.json)", run_result.client_deck.manifest_path))
    elif run_result.client_deck_path:
        targets.append(DownloadTarget("Client Kickoff Deck (.pptx)", run_result.client_deck_path))
    if run_result.scope_baseline is not None:
        targets.append(DownloadTarget("Scope Baseline (.docx)", run_result.scope_baseline.file_path))
    elif run_result.scope_baseline_path:
        targets.append(DownloadTarget("Scope Baseline (.docx)", run_result.scope_baseline_path))
    return targets


def is_admin_unlocked(entered_passphrase: str, configured_passphrase: str) -> bool:
    """HTL-27 / HTL-75: the Advanced (admin) and Manage Runs sections unlock on a match against
    the configured passphrase (``config.admin_passphrase``: an env var locally, a Secret Manager value
    in production). Surrounding whitespace is stripped from both to ensure resilience against
    clipboard formatting. An empty configured passphrase never unlocks, even against an empty entry --
    there is always a non-empty value configured in practice (the dev-only placeholder, at worst),
    so this is a defensive refusal, not a usable bypass.
    """
    if not configured_passphrase or not entered_passphrase:
        return False
    return entered_passphrase.strip() == configured_passphrase.strip()


def is_generation_unlocked(entered_passphrase: str, configured_passphrase: str) -> bool:
    """HTL-46: Gated generation actions unlock only on an exact, non-empty match against the
    configured passphrase (``config.generation_passphrase``: an env var locally, a Secret Manager
    value in production). An empty configured passphrase never unlocks, even against an empty entry.
    """
    if not configured_passphrase:
        return False
    return entered_passphrase == configured_passphrase


DEFAULT_GENERATION_TTL_SECONDS = 1800  # 30 minutes


def is_generation_session_unlocked(
    ttl_seconds: int = DEFAULT_GENERATION_TTL_SECONDS,
    now: Optional[float] = None,
) -> bool:
    """Checks whether generation is currently unlocked and within the active TTL window.
    If the unlock timestamp is missing, invalid, or expired, purges session keys and returns False.
    """
    import time
    import streamlit as st

    current_time = time.time() if now is None else now
    unlocked_at = st.session_state.get("generation_unlocked_at")

    if unlocked_at is None or not isinstance(unlocked_at, (int, float)):
        st.session_state.pop("generation_unlocked", None)
        st.session_state.pop("generation_unlocked_at", None)
        return False

    if (current_time - unlocked_at) > ttl_seconds or unlocked_at > current_time:
        st.session_state.pop("generation_unlocked", None)
        st.session_state.pop("generation_unlocked_at", None)
        return False

    return True


def unlock_generation_session(now: Optional[float] = None) -> None:
    """Sets the generation unlock timestamp in session state."""
    import time
    import streamlit as st

    current_time = time.time() if now is None else now
    st.session_state["generation_unlocked_at"] = current_time
    st.session_state["generation_unlocked"] = True


def lock_generation_session() -> None:
    """Explicitly clears the generation unlock session keys."""
    import streamlit as st

    st.session_state.pop("generation_unlocked", None)
    st.session_state.pop("generation_unlocked_at", None)


def resolve_llm_settings(
    admin_unlocked: bool,
    provider: str = "",
    model: str = "",
    mock: bool = False,
    cache_mode: str = "off",
):
    """HTL-27: when the admin section was never unlocked for this run, the provider, model, mock
    toggle, and cache mode are never read from the (in that case invisible and inert) admin
    widgets at all -- every run instead uses fixed, safe defaults: the server's configured real
    provider and its default model, mock off, and cache off. Only an unlocked admin's actual
    selections are ever passed through.
    """
    if not admin_unlocked:
        return config.default_provider, "", False, "off"
    return provider, model, mock, cache_mode


def build_app_llm_client(provider: str, model: str, mock: bool, cache_mode: str):
    """HTL-16/HTL-21: the app's only entry point for constructing an LLM client is the one
    shared factory. No API key field exists anywhere in this module, locked or unlocked; keys
    always come from the server-side config/secrets (HTL-15/HTL-21), never from a value typed
    into the page.
    """
    return build_llm_client(
        provider=provider,
        model=model or None,
        anthropic_api_key=config.anthropic_api_key,
        openai_api_key=config.openai_api_key,
        cache_mode=cache_mode,
        mock=mock,
    )


def _new_run_output_dir() -> Path:
    """Each submitted run gets its own disposable output folder so concurrent app sessions
    (Group 5's concurrency-readiness note) don't collide on file names."""
    return Path(tempfile.mkdtemp(prefix="startup_kit_app_run_"))


# HTL-28: real per-stage progress. orchestrator.run()/run_reingest() report real stage
# boundaries ('ingesting', 'extracting', 'validating', 'generating') through an on_progress
# callback as they actually happen; this maps each real stage to a user-facing label, replacing
# HTL-17's interim single generic spinner message with text reflecting the actual callback-
# reported stage, never a simulated or timed sequence.
STAGE_LABELS = {
    "ingesting": "Ingesting documents...",
    "extracting": "Running extraction...",
    "validating": "Validating...",
    "generating": "Generating documents...",
}


def progress_status_label(stage: str, detail: str = "") -> str:
    """Pure function: the live status text for a real on_progress(stage, detail) call. An
    unrecognized stage still shows something sensible (the raw stage name) rather than failing,
    since this must never be the reason a real run's progress display breaks.
    """
    base = STAGE_LABELS.get(stage, stage.capitalize() if stage else "Working")
    return f"{base} ({detail})" if detail else base


# HTL-28: minimum duration (in seconds) each stage remains visible on screen before
# the next stage or final completion is allowed to replace it. 1.0 second provides
# comfortable human legibility without introducing unnecessary delay.
MIN_STAGE_DISPLAY_SECONDS: float = 1.0


class StageStatusUpdater:
    """HTL-28: Manages stage progress updates with a minimum display duration.

    Ensures that once a stage's status label is displayed, it remains visible for at least
    `min_display_seconds` before being replaced by the next stage or by final completion.
    """

    def __init__(
        self,
        status_box: Any,
        last_stage_ref: List[Optional[str]],
        min_display_seconds: float = MIN_STAGE_DISPLAY_SECONDS,
        time_fn=time.time,
        sleep_fn=time.sleep,
    ):
        self.status_box = status_box
        self.last_stage_ref = last_stage_ref
        self.min_display_seconds = min_display_seconds
        self.time_fn = time_fn
        self.sleep_fn = sleep_fn
        self.last_update_time: Optional[float] = None

    def update(self, stage: str, detail: str = "") -> None:
        if self.last_update_time is not None and self.min_display_seconds > 0:
            elapsed = self.time_fn() - self.last_update_time
            remaining = self.min_display_seconds - elapsed
            if remaining > 0:
                self.sleep_fn(remaining)
        self.last_stage_ref[0] = stage
        label = progress_status_label(stage, detail)
        self.status_box.update(label=label)
        self.status_box.write(label)
        self.last_update_time = self.time_fn()

    def complete(self, completion_label: str) -> None:
        if self.last_update_time is not None and self.min_display_seconds > 0:
            elapsed = self.time_fn() - self.last_update_time
            remaining = self.min_display_seconds - elapsed
            if remaining > 0:
                self.sleep_fn(remaining)
        self.status_box.update(label=completion_label, state="complete")


# HTL-26: on a failed run, the app must show a clear, specific error message -- never a bare
# generic message like "Something went wrong" and never a raw Python traceback. The real stage
# reached (as reported by the same on_progress callback used for the status display) names the
# failure precisely, matching the spec's own example ("extraction failed: Anthropic API returned
# an error") instead of a flat, un-specific "Run failed: ...".
STAGE_FAILURE_LABELS = {
    "ingesting": "ingestion",
    "extracting": "extraction",
    "validating": "validation",
    "generating": "document generation",
}


def format_run_error(exc: BaseException, last_stage: Optional[str] = None) -> str:
    """Pure function: builds the "{stage or operation} failed: {concise reason}" message shown
    for any run failure that isn't the specific HTL-20 no-provider-configured case (that one is
    already a complete, specific message on its own and is shown as-is).

    `str(exc)` alone is used as the reason. For the exceptions this app actually raises/catches
    (HTL-20's RuntimeError, LLM/API client errors, validation errors), `str(exc)` is a short,
    human-written description -- never a multi-line traceback -- so it is both safe (no internal
    file paths/line numbers/stack frames) and specific enough for a user to usefully report. A
    full traceback is deliberately never surfaced here.
    """
    stage_label = STAGE_FAILURE_LABELS.get(last_stage, "run")
    reason = str(exc).strip() or exc.__class__.__name__
    for label in ("ingestion", "extraction", "validation", "document generation", "run"):
        if reason.startswith(f"{label} failed:"):
            return reason
    return f"{stage_label} failed: {reason}"


def format_provider_name(provider: Optional[str]) -> str:
    """Format provider string into display name (e.g. anthropic -> Anthropic, openai -> OpenAI)."""
    p = (provider or config.default_provider or "anthropic").strip()
    p_lower = p.lower()
    if p_lower == "anthropic":
        return "Anthropic"
    if p_lower in ("openai", "open-ai", "gpt", "chatgpt"):
        return "OpenAI"
    if p_lower == "mock":
        return "Mock"
    return p.capitalize()


def resolve_fallback_provider(primary_provider: Optional[str]) -> str:
    """Determine the symmetric fallback provider display name given the primary provider."""
    primary_display = format_provider_name(primary_provider)
    if primary_display == "OpenAI":
        return "Anthropic"
    return "OpenAI"


def format_fallback_message(
    fallback_domains: Sequence[str],
    primary_provider: Optional[str] = None,
) -> str:
    """HTL-32: builds the confirmation or fallback message shown on the results screen.

    - When fallback_domains is empty: e.g. "Ran entirely on Anthropic."
    - When fallback_domains is non-empty: e.g. "Fell back to OpenAI for: Scope Decomposition, Deliverables."
    """
    if not fallback_domains:
        provider_name = format_provider_name(primary_provider)
        return f"Ran entirely on {provider_name}."

    fallback_provider = resolve_fallback_provider(primary_provider)
    domains_str = ", ".join(fallback_domains)
    return f"Fell back to {fallback_provider} for: {domains_str}."


def _run_generate(
    uploaded_sow_files=None,
    uploaded_supporting_files=None,
    start_date_text: str = "",
    governance_tier: str = "",
    contract_type: str = "",
    pmo_lead: str = "",
    delivery_lead: str = "",
    talent_pm: str = "",
    provider: str = "",
    model: str = "",
    mock: bool = False,
    cache_mode: str = "off",
    outputs: Optional[OutputSelection] = None,
    on_progress=None,
    pause_for_review: bool = False,
    uploaded_files=None,
) -> RunResult:
    if outputs is None:
        outputs = OutputSelection()
    llm_client = build_app_llm_client(provider=provider, model=model, mock=mock, cache_mode=cache_mode)
    controller = StartupKitController(llm_client=llm_client)
    sow_files = uploaded_sow_files if uploaded_sow_files is not None else (uploaded_files or [])
    supp_files = uploaded_supporting_files or []
    sow_docs = [(f.name, f.getvalue(), "sow") for f in sow_files]
    supp_docs = [(f.name, f.getvalue(), "supporting") for f in supp_files]
    input_documents = sow_docs + supp_docs
    output_dir = _new_run_output_dir()
    start_date = parse_start_date(start_date_text)
    return controller.run(
        input_documents=input_documents,
        output_dir=output_dir,
        tier_override=governance_tier,
        contract_type_override=contract_type or None,
        pmo_lead=pmo_lead,
        delivery_lead=delivery_lead,
        talent_pm=talent_pm,
        outputs=outputs,
        start_date=start_date,
        on_progress=on_progress,
        pause_for_review=pause_for_review,
        retry_hook=build_resolver_retry_hook(max_retries=config.max_extraction_retries),
    )


def _run_reingest(
    uploaded_kit_file,
    start_date_text: str,
    governance_tier: str,
    contract_type: str,
    pmo_lead_field: str,
    delivery_lead_field: str,
    talent_pm_field: str,
    provider: str,
    model: str,
    mock: bool,
    cache_mode: str,
    outputs: OutputSelection,
    on_progress=None,
) -> RunResult:
    llm_client = build_app_llm_client(provider=provider, model=model, mock=mock, cache_mode=cache_mode)
    controller = StartupKitController(llm_client=llm_client)
    output_dir = _new_run_output_dir()
    start_date = parse_start_date(start_date_text)
    return controller.run_reingest(
        docx_source=(uploaded_kit_file.name, uploaded_kit_file.getvalue()),
        output_dir=output_dir,
        # HTL-23: the app always writes a new file; there is no in-place-overwrite option here.
        always_write_new_file=True,
        pmo_lead=resolve_app_role(pmo_lead_field),
        delivery_lead=resolve_app_role(delivery_lead_field),
        talent_pm=resolve_app_role(talent_pm_field),
        tier_override=governance_tier or None,
        contract_type_override=contract_type or None,
        outputs=outputs,
        start_date=start_date,
        on_progress=on_progress,
    )


def _render_results(run_result: RunResult) -> None:
    import streamlit as st

    if run_result.paused:
        st.info(
            f"Run {run_result.run_id} created and awaiting review. "
            "Final documents will be generated once approved."
        )
        return

    st.success("Run complete.")
    st.metric("Readiness score", f"{run_result.readiness_score:.1f}%")

    fallback_msg = format_fallback_message(run_result.fallback_domains, run_result.primary_provider)
    if run_result.fallback_domains:
        st.warning(fallback_msg)
    else:
        st.info(fallback_msg)

    baseline = run_result.baseline
    if baseline is not None:
        if baseline.readiness_breakdown:
            st.caption("Readiness breakdown")
            st.table(
                [{"Category": k, "Score": v} for k, v in baseline.readiness_breakdown.items()]
            )
        if baseline.gate_decision is not None:
            st.write(f"Gate decision status: **{baseline.gate_decision.gate_decision_status}**")
        if baseline.open_questions:
            with st.expander(f"Open questions / clarifications ({len(baseline.open_questions)})"):
                for q in baseline.open_questions:
                    st.write(f"- {q}")

    if run_result.validation_report is not None and run_result.validation_report.findings:
        with st.expander(f"Validation findings ({len(run_result.validation_report.findings)})"):
            for finding in run_result.validation_report.findings:
                st.write(f"**[{finding.severity.upper()}]** {finding.message} :gray[({finding.invariant_id})]")

    targets = collect_download_targets(run_result)
    if targets:
        # INVESTIGATE 2: st.download_button genuinely pushes bytes straight to the browser's own
        # save dialog (data is bytes here, so Streamlit uses the "application/octet-stream" MIME
        # type, which every major browser downloads rather than displays inline) -- there is no
        # separate server-side save the user needs to go find. The actual gap was that the label
        # never showed the real generated file name, so after a silent, successful download a user
        # had no way to know what file to look for. The label now always includes it.
        st.caption("Download generated files (each button saves the named file via your browser's own download)")
        drive_items = []
        for target in targets:
            if target.path.exists():
                st.download_button(
                    label=f"Download {target.label}: {target.path.name}",
                    data=target.path.read_bytes(),
                    file_name=target.path.name,
                    mime="application/octet-stream",
                    key=f"download::{target.path}",
                )
                drive_items.append(
                    drive_export.DriveExportItem(
                        label=target.label,
                        filename=target.path.name,
                        load_bytes=lambda p=target.path: p.read_bytes(),
                    )
                )
        if drive_items:
            drive_export.render_drive_export_controls(
                drive_items,
                key_prefix=f"generate::{targets[0].path.parent}",
            )


def _output_selection_from_checkboxes(
    kit: bool = False,
    checklist: bool = False,
    workbook: bool = False,
    slides: bool = False,
    client_deck: bool = False,
    scope_baseline: bool = False,
) -> OutputSelection:
    return OutputSelection(
        kit=kit,
        checklist=False,
        workbook=workbook,
        slides=slides,
        client_deck=client_deck,
        scope_baseline=scope_baseline,
    )


# Item 3 / HTL-31: both the Generate and Re-ingest tabs used to wrap all their fields in st.form,
# which only commits a widget's value to st.session_state on that form's own submit button -- and
# since app.py's page router only renders the currently-selected page's widgets, navigating to the
# Fact Review page and back unmounts every one of these widgets, silently dropping an in-progress
# edit (the exact same root cause as the Fact Review regression, see state_persistence.py). The fix
# reuses that same module rather than a second mechanism: st.form is removed below, each field's
# current value is persisted into its own store the instant it changes, and that store (not the
# widget's own, page-switch-fragile session_state key) supplies the widget's value on every render.
# HTL-31: file uploaders are now persisted into this same store as well (storing the uploaded
# filename and bytes in state_persistence.PersistedUpload), closing the one previously-unhandled
# exception across page switches.
GENERATE_STORE = "generate_form_values"
REINGEST_STORE = "reingest_form_values"


def _persisted_text(store_key: str, field_key: str, label: str, default: str = "", widget_fn=None, **kwargs) -> str:
    import streamlit as st

    widget_fn = widget_fn or st.text_input
    current = state_persistence.persisted_value(store_key, field_key, default)
    on_change = lambda fk=field_key: state_persistence.sync_to_store(store_key, fk, fk)  # noqa: E731
    return widget_fn(label, value=current, key=field_key, on_change=on_change, **kwargs)


def _persisted_checkbox(
    store_key: str, field_key: str, label: str, default: bool = False, widget_fn=None, **kwargs
) -> bool:
    import streamlit as st

    widget_fn = widget_fn or st.checkbox
    current = state_persistence.persisted_value(store_key, field_key, default)
    on_change = lambda fk=field_key: state_persistence.sync_to_store(store_key, fk, fk)  # noqa: E731
    return widget_fn(label, value=bool(current), key=field_key, on_change=on_change, **kwargs)


def _persisted_selectbox(
    store_key: str, field_key: str, label: str, options: List[str], default: str, widget_fn=None, **kwargs
) -> str:
    import streamlit as st

    widget_fn = widget_fn or st.selectbox
    current = state_persistence.persisted_value(store_key, field_key, default)
    index = resolve_select_index(current, options, default)
    on_change = lambda fk=field_key: state_persistence.sync_to_store(store_key, fk, fk)  # noqa: E731
    return widget_fn(label, options, index=index, key=field_key, on_change=on_change, **kwargs)


def _render_admin_gate(
    key_prefix: str,
    caption_unlocked: Optional[str] = None,
    caption_locked: Optional[str] = None,
) -> bool:
    """HTL-27 / HTL-86: a collapsed, closed-by-default "Advanced (admin)" expander. An ordinary user never
    sees provider/model/mock/cache-mode controls at all -- they render only after this gate
    reports unlocked. Rendered outside any st.form, since a passphrase check needs to take effect
    immediately (a form only reacts on its own submit button)."""
    import streamlit as st

    unlocked_key = f"{key_prefix}_admin_unlocked"
    if unlocked_key not in st.session_state:
        st.session_state[unlocked_key] = False

    with st.expander("Advanced (admin)", expanded=False):
        if st.session_state[unlocked_key]:
            st.caption(
                caption_unlocked
                or "Unlocked: LLM provider/model, mock mode, and cache mode are set below."
            )
        else:
            st.caption(
                caption_locked
                or "Standard settings are pre-configured for production generation. Administrator credentials are only required for developer diagnostics and model overrides."
            )
            entered = st.text_input(
                "Admin passphrase", type="password", key=f"{key_prefix}_admin_passphrase_input"
            )
            if st.button("Unlock", key=f"{key_prefix}_admin_unlock_button", type="primary"):
                if is_admin_unlocked(entered, config.admin_passphrase):
                    st.session_state[unlocked_key] = True
                    st.rerun()
                else:
                    st.error("Incorrect passphrase.")
    return st.session_state[unlocked_key]


def _render_generation_gate(key_prefix: str) -> bool:
    """HTL-46: Shared generation passphrase gate protecting billed LLM generation actions.
    When locked, hides file uploader and generation trigger widgets completely and renders
    a passphrase unlock input inside a collapsed expander. Unlocking sets shared timestamped session state.
    """
    import streamlit as st

    if is_generation_session_unlocked():
        st.caption("Generation unlocked for this session.")
        return True

    with st.expander("Generation access", expanded=False):
        st.caption("Enter the generation passphrase to unlock document generation and file upload.")
        entered = st.text_input(
            "Generation passphrase", type="password", key=f"{key_prefix}_gen_passphrase_input"
        )
        if st.button("Unlock generation", key=f"{key_prefix}_gen_unlock_button", type="primary"):
            if is_generation_unlocked(entered, config.generation_passphrase):
                unlock_generation_session()
                st.rerun()
            else:
                st.error("Incorrect generation passphrase.")
    return False


def render() -> None:
    import streamlit as st

    # Defensive safeguard: ensure running flags are reset if no input files are present
    if st.session_state.get("gen_is_running"):
        stored_sow = state_persistence.persisted_value(GENERATE_STORE, "gen_sow_files", [])
        if not stored_sow and not st.session_state.get("gen_sow_uploader"):
            st.session_state["gen_is_running"] = False

    if st.session_state.get("reingest_is_running"):
        stored_reingest = state_persistence.persisted_value(REINGEST_STORE, "reingest_uploaded_file", None)
        if not stored_reingest and not st.session_state.get("reingest_file"):
            st.session_state["reingest_is_running"] = False

    st.title("Generate a Startup Kit")
    st.caption(
        "Upload a Statement of Work (SOW) or supporting project documents to automatically generate a complete PMO Startup Kit, Delivery Workbook, and PS Governance Kickoff deck."
    )

    show_reingest_tab = bool(st.session_state.get("gen_admin_unlocked", False))
    tab_labels = ["Generate from SOW upload"]
    if show_reingest_tab:
        tab_labels.append("Re-ingest an existing Kit")
    tabs = st.tabs(tab_labels)
    tab_generate = tabs[0]
    tab_reingest = tabs[1] if show_reingest_tab else None

    with tab_generate:
        admin_unlocked_gen = _render_admin_gate("gen")
        generation_unlocked_gen = _render_generation_gate("gen")

        if generation_unlocked_gen:
            # 1. Statement of Work (SOW) Slot [Required]
            stored_sow_files = state_persistence.persisted_value(GENERATE_STORE, "gen_sow_files", [])
            if stored_sow_files and not st.session_state.get("gen_sow_uploader"):
                sow_label = ", ".join(f.name for f in stored_sow_files)
                st.info(f"Using previously uploaded SOW: {sow_label} -- choose a different file to replace it.")

            def _sync_sow_upload():
                st.session_state.pop("generate_run_result", None)
                widget_files = st.session_state.get("gen_sow_uploader")
                if widget_files:
                    files = widget_files if isinstance(widget_files, list) else [widget_files]
                    state_persistence.get_store(GENERATE_STORE)["gen_sow_files"] = [
                        state_persistence.PersistedUpload(f.name, f.getvalue()) for f in files
                    ]

            uploaded_sow_files = st.file_uploader(
                "Upload Statement of Work (SOW / Exhibit A / Attachments) * [Required]",
                type=["pdf", "docx", "pptx", "txt", "md"],
                accept_multiple_files=True,
                key="gen_sow_uploader",
                on_change=_sync_sow_upload,
            )

            if uploaded_sow_files:
                state_persistence.get_store(GENERATE_STORE)["gen_sow_files"] = [
                    state_persistence.PersistedUpload(f.name, f.getvalue()) for f in uploaded_sow_files
                ]
                effective_sow_files = uploaded_sow_files
            else:
                effective_sow_files = state_persistence.persisted_value(GENERATE_STORE, "gen_sow_files", [])

            # 2. Supporting Documents Slot [Optional]
            stored_supporting_files = state_persistence.persisted_value(GENERATE_STORE, "gen_supporting_files", [])
            if stored_supporting_files and not st.session_state.get("gen_supporting_uploader"):
                supp_label = ", ".join(f.name for f in stored_supporting_files)
                st.info(f"Using previously uploaded supporting documents: {supp_label} -- choose a different file to replace it.")

            def _sync_supporting_upload():
                st.session_state.pop("generate_run_result", None)
                widget_files = st.session_state.get("gen_supporting_uploader")
                if widget_files:
                    files = widget_files if isinstance(widget_files, list) else [widget_files]
                    state_persistence.get_store(GENERATE_STORE)["gen_supporting_files"] = [
                        state_persistence.PersistedUpload(f.name, f.getvalue()) for f in files
                    ]

            uploaded_supporting_files = st.file_uploader(
                "Upload Supporting Documents (meeting notes, technical assessments, etc.) [Optional]",
                type=["pdf", "docx", "pptx", "txt", "md"],
                accept_multiple_files=True,
                key="gen_supporting_uploader",
                on_change=_sync_supporting_upload,
            )

            if uploaded_supporting_files:
                state_persistence.get_store(GENERATE_STORE)["gen_supporting_files"] = [
                    state_persistence.PersistedUpload(f.name, f.getvalue()) for f in uploaded_supporting_files
                ]
                effective_supporting_files = uploaded_supporting_files
            else:
                effective_supporting_files = state_persistence.persisted_value(GENERATE_STORE, "gen_supporting_files", [])

            start_date_text = _persisted_text(
                GENERATE_STORE, "gen_start_date", "Project start date (YYYY-MM-DD, optional)"
            )
            # Item 8: the default governance tier now matches the server's configured default
            # (config.default_governance_tier) instead of a hardcoded index, consistent with how the
            # Fact Review screen shows whatever the baseline itself carries -- no more silently
            # diverging defaults between the two screens.
            governance_tier = _persisted_selectbox(
                GENERATE_STORE, "gen_tier", "Governance tier", GOVERNANCE_TIERS, config.default_governance_tier
            )
            # Item 4: contract type is a shared, closed-set dropdown (src/review_ui/constants.py),
            # identical to the Fact Review screen's own contract-type field.
            contract_type = _persisted_selectbox(
                GENERATE_STORE, "gen_contract_type", "Contract type", CONTRACT_TYPES, config.default_contract_type
            )
            pmo_lead = _persisted_text(GENERATE_STORE, "gen_pmo_lead", "PMO Lead")
            delivery_lead = _persisted_text(GENERATE_STORE, "gen_delivery_lead", "Delivery Lead / Manager")
            talent_pm = _persisted_text(GENERATE_STORE, "gen_talent_pm", "Talent PM")
            if admin_unlocked_gen:
                provider = _persisted_selectbox(
                    GENERATE_STORE, "gen_provider", "LLM provider (admin)", LLM_PROVIDERS, config.default_provider
                )
                # Item 5: the model field is a dropdown of known-valid model names, not free text.
                model_options = [PROVIDER_DEFAULT_MODEL_LABEL] + MODEL_OPTIONS_BY_PROVIDER.get(provider, [])
                model_choice = _persisted_selectbox(
                    GENERATE_STORE, "gen_model", "Model (admin, optional -- uses provider default if left as-is)",
                    model_options, PROVIDER_DEFAULT_MODEL_LABEL,
                )
                model = "" if model_choice == PROVIDER_DEFAULT_MODEL_LABEL else model_choice
                mock = _persisted_checkbox(
                    GENERATE_STORE, "gen_mock",
                    "Mock mode (admin; run the offline client against my own upload, no API keys required)",
                )
                cache_mode = _persisted_selectbox(
                    GENERATE_STORE, "gen_cache_mode", "LLM cache mode (admin)", LLM_CACHE_MODES_IN_APP, "off"
                )
            else:
                provider, model, mock, cache_mode = "", "", False, "off"
            is_programmatic_gen = (contract_type or "").strip().lower() in ("programmatic", "retainer")
            st.caption("Outputs to produce")
            col1, col2, col3, col4, col5 = st.columns(5)
            client_deck = _persisted_checkbox(
                GENERATE_STORE, "gen_out_client_deck", "Client Kickoff Deck", False, widget_fn=col1.checkbox
            )
            slides = _persisted_checkbox(
                GENERATE_STORE, "gen_out_slides", "PS Governance Kickoff", False, widget_fn=col2.checkbox
            )
            if is_programmatic_gen:
                workbook = False
                col3.checkbox(
                    "Delivery Workbook",
                    value=False,
                    disabled=True,
                    help="Not applicable for Programmatic contracts (governed via sprint backlogs and PMO governance decks rather than fixed WBS workbooks).",
                    key="gen_out_workbook_disabled",
                )
            else:
                workbook = _persisted_checkbox(
                    GENERATE_STORE, "gen_out_workbook", "Delivery Workbook", False, widget_fn=col3.checkbox
                )
            scope_baseline = _persisted_checkbox(
                GENERATE_STORE, "gen_out_scope_baseline", "Scope Baseline", False, widget_fn=col4.checkbox
            )
            kit = False
            if admin_unlocked_gen:
                kit = _persisted_checkbox(
                    GENERATE_STORE, "gen_out_kit", "Startup Kit", False, widget_fn=col5.checkbox
                )
            if is_programmatic_gen:
                st.caption("ℹ️ Delivery Workbook is disabled: Programmatic contracts use agile sprint backlogs and governance decks instead of fixed schedule workbooks.")
            # HTL-29: "Review before finalizing" toggle, checked by default.
            review_before_finalizing = _persisted_checkbox(
                GENERATE_STORE, "gen_review_before_finalizing", "Review before finalizing", True
            )
            is_gen_running = st.session_state.get("gen_is_running", False)
            has_gen_result = st.session_state.get("generate_run_result") is not None
            gen_disabled = is_gen_running or has_gen_result
            submitted = st.button("Generate", key="gen_submit_button", disabled=gen_disabled, type="primary")

            if submitted:
                sow_names = [f.name for f in (effective_sow_files or [])]
                supp_names = [f.name for f in (effective_supporting_files or [])]
                outputs = _output_selection_from_checkboxes(
                    kit=kit, workbook=workbook, slides=slides, client_deck=client_deck, scope_baseline=scope_baseline
                )
                error = validate_generate_inputs(
                    sow_file_names=sow_names,
                    start_date_text=start_date_text,
                    supporting_file_names=supp_names,
                    outputs=outputs,
                )
                if error:
                    st.error(error)
                else:
                    st.session_state["gen_is_running"] = True
                    st.rerun()

            if is_gen_running:
                sow_names = [f.name for f in (effective_sow_files or [])]
                supp_names = [f.name for f in (effective_supporting_files or [])]
                outputs = _output_selection_from_checkboxes(
                    kit=kit, workbook=workbook, slides=slides, client_deck=client_deck, scope_baseline=scope_baseline
                )
                error = validate_generate_inputs(
                    sow_file_names=sow_names,
                    start_date_text=start_date_text,
                    supporting_file_names=supp_names,
                    outputs=outputs,
                )
                if error:
                    st.session_state["gen_is_running"] = False
                    st.error(error)
                else:
                    last_stage: List[Optional[str]] = [None]
                    try:
                        resolved_provider, resolved_model, resolved_mock, resolved_cache_mode = resolve_llm_settings(
                            admin_unlocked_gen, provider=provider, model=model, mock=mock, cache_mode=cache_mode
                        )
                        # Item 6/HTL-28: a visible, live progress indicator that reflects the real
                        # callback-reported stage (not a simulated or timed sequence) so the user
                        # isn't left wondering whether anything is happening during a run that can
                        # take a while.
                        with st.status("Starting...", expanded=True) as status_box:
                            status_updater = StageStatusUpdater(status_box, last_stage)
                            result = _run_generate(
                                uploaded_sow_files=effective_sow_files,
                                uploaded_supporting_files=effective_supporting_files,
                                start_date_text=start_date_text,
                                governance_tier=governance_tier,
                                contract_type=contract_type,
                                pmo_lead=pmo_lead,
                                delivery_lead=delivery_lead,
                                talent_pm=talent_pm,
                                provider=resolved_provider,
                                model=resolved_model,
                                mock=resolved_mock,
                                cache_mode=resolved_cache_mode,
                                outputs=outputs,
                                on_progress=status_updater.update,
                                pause_for_review=review_before_finalizing,
                            )
                            completion_label = "Awaiting review." if result.paused else "Run complete."
                            status_updater.complete(completion_label)
                        st.session_state["generate_run_result"] = result
                    except ScopeBaselineCritiqueError as exc:
                        st.error(review_facts.format_scope_baseline_critique_error(exc))
                    except RuntimeError as exc:
                        # HTL-20/HTL-26: no silent mock fall-back; the exact build_llm_client error is
                        # already a complete, specific message on its own and is surfaced as-is, never
                        # a stack trace.
                        st.error(str(exc))
                    except Exception as exc:  # noqa: BLE001 -- HTL-26: a clear, stage-specific message,
                        # never a bare "something went wrong" and never a raw traceback.
                        st.error(format_run_error(exc, last_stage[0]))
                    finally:
                        st.session_state["gen_is_running"] = False

            if st.session_state.get("generate_run_result") is not None:
                _render_results(st.session_state["generate_run_result"])

    if tab_reingest is not None:
        with tab_reingest:
            admin_unlocked_r = _render_admin_gate("reingest")
            generation_unlocked_r = _render_generation_gate("reingest")

            if generation_unlocked_r:
                stored_reingest_file = state_persistence.persisted_value(REINGEST_STORE, "reingest_uploaded_file", None)
                if stored_reingest_file and not st.session_state.get("reingest_file"):
                    st.info(f"Using previously uploaded: {stored_reingest_file.name} -- choose a different file to replace it.")

                def _sync_reingest_upload():
                    st.session_state.pop("reingest_run_result", None)
                    widget_file = st.session_state.get("reingest_file")
                    if widget_file:
                        state_persistence.get_store(REINGEST_STORE)["reingest_uploaded_file"] = (
                            state_persistence.PersistedUpload(widget_file.name, widget_file.getvalue())
                        )

                uploaded_kit_file = st.file_uploader(
                    "Upload an existing *_Startup_Kit.docx file to re-ingest",
                    type=["docx"],
                    key="reingest_file",
                    on_change=_sync_reingest_upload,
                )

                if uploaded_kit_file:
                    state_persistence.get_store(REINGEST_STORE)["reingest_uploaded_file"] = (
                        state_persistence.PersistedUpload(uploaded_kit_file.name, uploaded_kit_file.getvalue())
                    )
                    effective_kit_file = uploaded_kit_file
                else:
                    effective_kit_file = state_persistence.persisted_value(REINGEST_STORE, "reingest_uploaded_file", None)

                start_date_text_r = _persisted_text(
                    REINGEST_STORE, "reingest_start_date", "Project start date (YYYY-MM-DD, optional)"
                )
                governance_tier_r = _persisted_selectbox(
                    REINGEST_STORE, "reingest_tier", "Governance tier override (optional)",
                    [""] + GOVERNANCE_TIERS, "",
                )
                # Item 4: contract type override is the same shared, closed-set dropdown as the Generate
                # tab and the Fact Review screen (blank = "no override", same as before).
                contract_type_r = _persisted_selectbox(
                    REINGEST_STORE, "reingest_contract_type", "Contract type override (optional)",
                    [""] + CONTRACT_TYPES, "",
                )
                pmo_lead_r = _persisted_text(
                    REINGEST_STORE, "reingest_pmo_lead", "PMO Lead override (blank = keep existing value)"
                )
                delivery_lead_r = _persisted_text(
                    REINGEST_STORE, "reingest_delivery_lead", "Delivery Lead override (blank = keep existing value)"
                )
                talent_pm_r = _persisted_text(
                    REINGEST_STORE, "reingest_talent_pm", "Talent PM override (blank = keep existing value)"
                )
                if admin_unlocked_r:
                    provider_r = _persisted_selectbox(
                        REINGEST_STORE, "reingest_provider", "LLM provider (admin)", LLM_PROVIDERS, config.default_provider
                    )
                    model_options_r = [PROVIDER_DEFAULT_MODEL_LABEL] + MODEL_OPTIONS_BY_PROVIDER.get(provider_r, [])
                    model_choice_r = _persisted_selectbox(
                        REINGEST_STORE, "reingest_model", "Model (admin, optional)",
                        model_options_r, PROVIDER_DEFAULT_MODEL_LABEL,
                    )
                    model_r = "" if model_choice_r == PROVIDER_DEFAULT_MODEL_LABEL else model_choice_r
                    mock_r = _persisted_checkbox(REINGEST_STORE, "reingest_mock", "Mock mode (admin)")
                    cache_mode_r = _persisted_selectbox(
                        REINGEST_STORE, "reingest_cache_mode", "LLM cache mode (admin)", LLM_CACHE_MODES_IN_APP, "off"
                    )
                else:
                    provider_r, model_r, mock_r, cache_mode_r = "", "", False, "off"
                st.caption("Outputs to regenerate")
                rcol1, rcol2, rcol3, rcol4, rcol5 = st.columns(5)
                client_deck_r = _persisted_checkbox(
                    REINGEST_STORE, "reingest_out_client_deck", "Client Kickoff Deck", False, widget_fn=rcol1.checkbox
                )
                slides_r = _persisted_checkbox(
                    REINGEST_STORE, "reingest_out_slides", "PS Governance Kickoff", False, widget_fn=rcol2.checkbox
                )
                workbook_r = _persisted_checkbox(
                    REINGEST_STORE, "reingest_out_workbook", "Delivery Workbook", False, widget_fn=rcol3.checkbox
                )
                scope_baseline_r = _persisted_checkbox(
                    REINGEST_STORE, "reingest_out_scope_baseline", "Scope Baseline", False, widget_fn=rcol4.checkbox
                )
                kit_r = False
                if admin_unlocked_r:
                    kit_r = _persisted_checkbox(
                        REINGEST_STORE, "reingest_out_kit", "Startup Kit", False, widget_fn=rcol5.checkbox
                    )
                is_reingest_running = st.session_state.get("reingest_is_running", False)
                has_reingest_result = st.session_state.get("reingest_run_result") is not None
                reingest_disabled = is_reingest_running or has_reingest_result
                submitted_r = st.button("Re-ingest and recalculate", key="reingest_submit_button", disabled=reingest_disabled, type="primary")

                if submitted_r:
                    outputs_r = _output_selection_from_checkboxes(
                        kit=kit_r, workbook=workbook_r, slides=slides_r, client_deck=client_deck_r, scope_baseline=scope_baseline_r
                    )
                    error = validate_reingest_inputs(
                        effective_kit_file.name if effective_kit_file else None,
                        start_date_text_r,
                        outputs=outputs_r,
                    )
                    if error:
                        st.error(error)
                    else:
                        st.session_state["reingest_is_running"] = True
                        st.rerun()

                if is_reingest_running:
                    outputs_r = _output_selection_from_checkboxes(
                        kit=kit_r, workbook=workbook_r, slides=slides_r, client_deck=client_deck_r, scope_baseline=scope_baseline_r
                    )
                    error = validate_reingest_inputs(
                        effective_kit_file.name if effective_kit_file else None,
                        start_date_text_r,
                        outputs=outputs_r,
                    )
                    if error:
                        st.session_state["reingest_is_running"] = False
                        st.error(error)
                    else:
                        last_stage_r: List[Optional[str]] = [None]
                        try:
                            resolved_provider_r, resolved_model_r, resolved_mock_r, resolved_cache_mode_r = resolve_llm_settings(
                                admin_unlocked_r, provider=provider_r, model=model_r, mock=mock_r, cache_mode=cache_mode_r
                            )
                            with st.status("Starting...", expanded=True) as status_box_r:
                                status_updater_r = StageStatusUpdater(status_box_r, last_stage_r)
                                result_r = _run_reingest(
                                    uploaded_kit_file=effective_kit_file,
                                    start_date_text=start_date_text_r,
                                    governance_tier=governance_tier_r,
                                    contract_type=contract_type_r,
                                    pmo_lead_field=pmo_lead_r,
                                    delivery_lead_field=delivery_lead_r,
                                    talent_pm_field=talent_pm_r,
                                    provider=resolved_provider_r,
                                    model=resolved_model_r,
                                    mock=resolved_mock_r,
                                    cache_mode=resolved_cache_mode_r,
                                    outputs=outputs_r,
                                    on_progress=status_updater_r.update,
                                )
                                status_updater_r.complete("Run complete.")
                            st.session_state["reingest_run_result"] = result_r
                        except ScopeBaselineCritiqueError as exc:
                            st.error(review_facts.format_scope_baseline_critique_error(exc))
                        except RuntimeError as exc:
                            st.error(str(exc))
                        except Exception as exc:  # noqa: BLE001 -- HTL-26: a clear, stage-specific message,
                            # never a bare "something went wrong" and never a raw traceback.
                            st.error(format_run_error(exc, last_stage_r[0]))
                        finally:
                            st.session_state["reingest_is_running"] = False

                if st.session_state.get("reingest_run_result") is not None:
                    _render_results(st.session_state["reingest_run_result"])
