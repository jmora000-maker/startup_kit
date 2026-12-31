"""UX-01: Tests for live stage and per-artifact progress feedback on Fact Review's Generate flow."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from streamlit.testing.v1 import AppTest

from src.core.models import ArtifactState, ProjectStartupCharter, StartupKitBaseline
from src.review_storage.local import LocalReviewStorage
from src.review_ui import artifact_status
from src.review_ui import facts as review_facts

APP_FILE = str(Path(__file__).parent.parent / "src" / "review_ui" / "app.py")


class _FakeBody:
    def __init__(self, calls):
        self._calls = calls

    def markdown(self, text: str) -> None:
        self._calls.append(("markdown", text))

    def download_button(self, *args, **kwargs) -> None:  # pragma: no cover - must never be called
        self._calls.append(("download_button", args, kwargs))


class _FakeContainerCtx:
    def __init__(self, calls):
        self._body = _FakeBody(calls)

    def __enter__(self):
        return self._body

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakePlaceholder:
    def __init__(self):
        self.renders = []

    def container(self):
        calls = []
        self.renders.append(calls)
        return _FakeContainerCtx(calls)


def test_render_live_artifact_statuses_empty_renders_nothing():
    placeholder = _FakePlaceholder()
    artifact_status.render_live_artifact_statuses({}, placeholder)
    assert placeholder.renders == []


def test_render_live_artifact_statuses_orders_keys_uses_badges_and_no_downloads():
    placeholder = _FakePlaceholder()
    artifact_status.render_live_artifact_statuses(
        {
            "kit": ArtifactState(status="complete"),
            "deck": {"status": "running"},
            "scope_baseline": ArtifactState(status="blocked"),
            "schedule": ArtifactState(status="failed"),
        },
        placeholder,
    )

    assert len(placeholder.renders) == 1
    rendered = placeholder.renders[0]
    assert all(kind == "markdown" for kind, *_ in rendered)
    lines = [text for _, text in rendered]
    assert lines == [
        "- **Scope Baseline** — `BLOCKED`",
        "- **Schedule / Delivery Workbook** — `FAILED`",
        "- **Kickoff Decks** — `RUNNING`",
        "- **Startup Kit** — `COMPLETE`",
    ]


def test_render_live_artifact_statuses_replaces_snapshot_on_update():
    placeholder = _FakePlaceholder()
    live = {"schedule": ArtifactState(status="running")}
    artifact_status.render_live_artifact_statuses(live, placeholder)

    live["schedule"] = ArtifactState(status="complete")
    live["deck"] = ArtifactState(status="running")
    artifact_status.render_live_artifact_statuses(live, placeholder)

    assert len(placeholder.renders) == 2
    assert [text for _, text in placeholder.renders[0]] == [
        "- **Schedule / Delivery Workbook** — `RUNNING`",
    ]
    assert [text for _, text in placeholder.renders[1]] == [
        "- **Schedule / Delivery Workbook** — `COMPLETE`",
        "- **Kickoff Decks** — `RUNNING`",
    ]


def test_generate_approved_run_invokes_on_artifact_update_after_persist(tmp_path: Path):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    baseline = StartupKitBaseline(
        project_name="UX01 Test Project",
        contract_type="Fixed Bid",
        governance_tier="Partnered",
        charter=ProjectStartupCharter(delivery_manager="Alex Rivera"),
    )
    run_id = storage.create_run(
        project_name=baseline.project_name,
        baseline=baseline.model_dump(mode="json"),
        validation_report={"findings": []},
    )
    storage.update_status(run_id, "approved", if_state="pending_review")

    events = []
    orig_update = storage.update_artifact_state

    def _tracking_update(rid, artifact_key, state_dict):
        events.append(("persist", artifact_key, state_dict["status"]))
        return orig_update(rid, artifact_key, state_dict)

    storage.update_artifact_state = _tracking_update

    def _on_progress(stage, detail=""):
        events.append(("progress", stage, detail))

    def _on_artifact_update(artifact_key, state):
        events.append(("callback", artifact_key, state.status))

    fake_result = SimpleNamespace(
        kit_path=None,
        checklist_path=None,
        workbook=None,
        slides=None,
        client_deck=None,
        scope_baseline=None,
        scope_baseline_path=None,
        artifacts={"schedule": ArtifactState(status="complete")},
    )

    class _FakeController:
        def generate_from_baseline(
            self,
            *,
            baseline,
            output_dir,
            outputs,
            start_date=None,
            on_progress=None,
            on_artifact_update=None,
        ):
            on_progress("generating", "Delivery Workbook")
            on_artifact_update("schedule", ArtifactState(status="running"))
            on_artifact_update("schedule", ArtifactState(status="complete"))
            return fake_result

    review_facts.generate_approved_run(
        run_id,
        storage=storage,
        controller=_FakeController(),
        on_progress=_on_progress,
        on_artifact_update=_on_artifact_update,
    )

    assert events == [
        ("progress", "generating", "Delivery Workbook"),
        ("persist", "schedule", "running"),
        ("callback", "schedule", "running"),
        ("persist", "schedule", "complete"),
        ("callback", "schedule", "complete"),
    ]


def test_app_fact_review_generate_wires_live_status_and_artifact_callbacks(tmp_path: Path, monkeypatch):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    baseline = StartupKitBaseline(
        project_name="UX01 Live AppTest",
        contract_type="Fixed Bid",
        governance_tier="Partnered",
        charter=ProjectStartupCharter(delivery_manager="Alex Rivera"),
    )
    run_id = storage.create_run(
        project_name=baseline.project_name,
        baseline=baseline.model_dump(mode="json"),
        validation_report={"findings": []},
    )
    storage.update_status(run_id, "approved", if_state="pending_review")

    monkeypatch.setattr("src.review_storage.get_review_storage", lambda: storage)
    monkeypatch.setattr("src.review_ui.app.get_review_storage", lambda: storage)

    captured_renders = []
    orig_render_live = artifact_status.render_live_artifact_statuses

    def _spy_render_live(artifacts, container):
        captured_renders.append({k: v.status for k, v in artifacts.items()})
        return orig_render_live(artifacts, container)

    monkeypatch.setattr("src.review_ui.artifact_status.render_live_artifact_statuses", _spy_render_live)
    monkeypatch.setattr("src.review_ui.generate.MIN_STAGE_DISPLAY_SECONDS", 0.0)

    def _fake_generate_approved_run(rid, storage=None, on_progress=None, on_artifact_update=None, **kwargs):
        assert on_progress is not None
        assert on_artifact_update is not None
        on_progress("generating", "Delivery Workbook")
        on_artifact_update("schedule", ArtifactState(status="running"))
        on_artifact_update("schedule", ArtifactState(status="complete"))
        storage.update_status(rid, "generated", if_state="approved")
        return {}, SimpleNamespace(artifacts={"schedule": ArtifactState(status="complete")})

    monkeypatch.setattr("src.review_ui.facts.generate_approved_run", _fake_generate_approved_run)

    stage_calls = []
    orig_updater = __import__("src.review_ui.generate", fromlist=["StageStatusUpdater"]).StageStatusUpdater

    class _FastUpdater(orig_updater):
        def __init__(self, status_box, last_stage_ref, **kwargs):
            kwargs.setdefault("min_display_seconds", 0.0)
            super().__init__(status_box, last_stage_ref, **kwargs)

        def update(self, stage, detail=""):
            stage_calls.append(("update", stage, detail))
            return super().update(stage, detail)

        def complete(self, completion_label):
            stage_calls.append(("complete", completion_label))
            return super().complete(completion_label)

    monkeypatch.setattr("src.review_ui.generate.StageStatusUpdater", _FastUpdater)

    at = AppTest.from_file(APP_FILE, default_timeout=15)
    at.session_state["app_page_selector"] = "Fact Review"
    at.session_state["fact_review_run_selector"] = run_id
    at.session_state[f"fact_review::{run_id}::is_generating"] = True
    at.run()

    assert not at.exception
    assert not at.error, [e.value for e in at.error]
    assert stage_calls == [
        ("update", "generating", "Delivery Workbook"),
        ("complete", "Done"),
    ]
    assert captured_renders == [
        {"schedule": "running"},
        {"schedule": "complete"},
    ]
    assert at.session_state[f"fact_review::{run_id}::is_generating"] is False
    assert any("generated successfully" in str(s.value) for s in at.success)
