"""RES-06 tests for escalation_notes on ReviewRun, both storage backends, fs_write_run, and Fact Review UI."""

import copy
import json
from datetime import datetime
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from src.core.models import ReviewRun, StartupKitBaseline
from src.review_storage.firestore import FirestoreReviewStorage
from src.review_storage.local import LocalReviewStorage
from src.storage import firestore_client as fs_client

BASELINE = StartupKitBaseline(project_name="Escalation Test Project").model_dump(mode="json")
VALIDATION_REPORT = {"findings": [{"invariant_id": "INV-18", "severity": "warning", "message": "Missing award date"}]}
ESCALATION_NOTES = [
    "INV-18 (sow_awarded_date): still missing after 2 extraction retries.",
    "INV-23 (contract_ambiguities[0].conflicting_clauses): citation still absent after 2 retries.",
]


class _FakeSnapshot:
    def __init__(self, data):
        self._data = copy.deepcopy(data) if data is not None else None
        self.exists = self._data is not None

    def to_dict(self):
        return copy.deepcopy(self._data) if self._data is not None else None


class _FakeSubCollection:
    def __init__(self, store):
        self._store = store

    def document(self, doc_id):
        return _FakeDocumentRef(self._store, doc_id)

    def stream(self):
        return []


class _FakeDocumentRef:
    def __init__(self, store, doc_id):
        self._store = store
        self._doc_id = doc_id
        self._subcollections = {}

    def get(self, transaction=None):
        return _FakeSnapshot(self._store.get(self._doc_id))

    def set(self, data):
        # Full document replace, matching real Firestore doc_ref.set(run_data)
        self._store[self._doc_id] = copy.deepcopy(data)

    def collection(self, name):
        return self._subcollections.setdefault(name, _FakeSubCollection({}))


class _FakeCollection:
    def __init__(self, store):
        self._store = store

    def document(self, doc_id):
        return _FakeDocumentRef(self._store, doc_id)


class _FakeFirestoreClient:
    def __init__(self):
        self.collections = {}

    def collection(self, name):
        return _FakeCollection(self.collections.setdefault(name, {}))


def test_review_run_escalation_notes_optional_and_backwards_compatible():
    run_without = ReviewRun(
        run_id="proj_20261229_120000",
        project_name="Escalation Test Project",
        state="pending_review",
        created_at=datetime(2026, 12, 29, 12, 0, 0),
        baseline=BASELINE,
        validation_report=VALIDATION_REPORT,
    )
    assert run_without.escalation_notes is None

    run_with = ReviewRun(
        run_id="proj_20261229_120000",
        project_name="Escalation Test Project",
        state="pending_review",
        created_at=datetime(2026, 12, 29, 12, 0, 0),
        baseline=BASELINE,
        validation_report=VALIDATION_REPORT,
        escalation_notes=ESCALATION_NOTES,
    )
    assert run_with.escalation_notes == ESCALATION_NOTES


def test_local_storage_roundtrips_and_preserves_escalation_notes(tmp_path):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    run_id = storage.create_run(
        "Escalation Test Project",
        BASELINE,
        VALIDATION_REPORT,
        escalation_notes=ESCALATION_NOTES,
    )

    run = storage.get_run(run_id)
    assert run.escalation_notes == ESCALATION_NOTES

    status_data = json.loads((storage.base_dir / run_id / "status.json").read_text(encoding="utf-8"))
    assert status_data["escalation_notes"] == ESCALATION_NOTES

    summaries = storage.list_runs()
    assert len(summaries) == 1
    assert not hasattr(summaries[0], "escalation_notes")

    corrected = {**BASELINE, "governance_tier": "Guided"}
    storage.save_corrected_baseline(run_id, corrected, {"run_id": run_id, "corrections": []})
    after_save = storage.get_run(run_id)
    assert after_save.baseline == corrected
    assert after_save.escalation_notes == ESCALATION_NOTES


def test_local_storage_legacy_run_without_escalation_notes_loads_none(tmp_path):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    run_id = storage.create_run("Legacy Project", BASELINE, VALIDATION_REPORT)

    status_data = json.loads((storage.base_dir / run_id / "status.json").read_text(encoding="utf-8"))
    assert "escalation_notes" not in status_data

    run = storage.get_run(run_id)
    assert run.escalation_notes is None


def test_firestore_save_corrected_baseline_preserves_escalation_notes():
    fake_db = _FakeFirestoreClient()
    storage = FirestoreReviewStorage(firestore_client=fake_db, bucket_name="test-bucket")

    with patch("src.review_storage.firestore.fs_sync_milestones"):
        run_id = storage.create_run(
            "Escalation Test Project",
            BASELINE,
            VALIDATION_REPORT,
            escalation_notes=ESCALATION_NOTES,
        )

    assert fake_db.collections["runs"][run_id]["escalation_notes"] == ESCALATION_NOTES
    assert storage.get_run(run_id).escalation_notes == ESCALATION_NOTES

    corrected = {**BASELINE, "governance_tier": "Guided"}
    audit = {"run_id": run_id, "facts": {"governance_tier": "human_corrected"}}
    with patch("src.review_storage.firestore.fs_sync_milestones"):
        storage.save_corrected_baseline(run_id, corrected, audit)

    stored_doc = fake_db.collections["runs"][run_id]
    assert stored_doc["escalation_notes"] == ESCALATION_NOTES
    assert stored_doc["review_audit"] == audit

    reloaded = storage.get_run(run_id)
    assert reloaded.baseline == corrected
    assert reloaded.escalation_notes == ESCALATION_NOTES


def test_fs_write_run_preserves_or_overwrites_escalation_notes():
    fake_db = _FakeFirestoreClient()
    fs_client.write_run(
        run_id="run_1",
        status="pending_review",
        project_name="Escalation Test Project",
        contract_type="Time and Materials",
        delivery_manager="DM",
        talent_pm="TPM",
        sow_awarded_date=None,
        baseline=BASELINE,
        validation_report=VALIDATION_REPORT,
        escalation_notes=ESCALATION_NOTES,
        client=fake_db,
    )

    # Full overwrite with escalation_notes=None must preserve existing notes.
    fs_client.write_run(
        run_id="run_1",
        status="approved",
        project_name="Escalation Test Project",
        contract_type="Time and Materials",
        delivery_manager="DM",
        talent_pm="TPM",
        sow_awarded_date=None,
        baseline=BASELINE,
        validation_report=VALIDATION_REPORT,
        escalation_notes=None,
        client=fake_db,
    )
    assert fake_db.collections["runs"]["run_1"]["escalation_notes"] == ESCALATION_NOTES

    # Passing an explicit new list replaces existing notes.
    updated_notes = ["Updated escalation note."]
    fs_client.write_run(
        run_id="run_1",
        status="approved",
        project_name="Escalation Test Project",
        contract_type="Time and Materials",
        delivery_manager="DM",
        talent_pm="TPM",
        sow_awarded_date=None,
        baseline=BASELINE,
        validation_report=VALIDATION_REPORT,
        escalation_notes=updated_notes,
        client=fake_db,
    )
    assert fake_db.collections["runs"]["run_1"]["escalation_notes"] == updated_notes


def test_firestore_legacy_run_without_escalation_notes_loads_none():
    fake_db = _FakeFirestoreClient()
    storage = FirestoreReviewStorage(firestore_client=fake_db, bucket_name="test-bucket")

    with patch("src.review_storage.firestore.fs_sync_milestones"):
        run_id = storage.create_run("Legacy Project", BASELINE, VALIDATION_REPORT)

    assert "escalation_notes" not in fake_db.collections["runs"][run_id]
    assert storage.get_run(run_id).escalation_notes is None


def test_fact_review_ui_renders_escalation_notes_banner_uncollapsed(tmp_path):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    run_id = storage.create_run(
        "Escalation Test Project",
        BASELINE,
        VALIDATION_REPORT,
        escalation_notes=ESCALATION_NOTES,
    )

    def _run_page():
        from src.review_ui import app as review_app

        review_app._render_fact_review_page()

    with patch("src.review_ui.app.get_review_storage", return_value=storage):
        at = AppTest.from_function(_run_page).run(timeout=30)

    assert not at.exception
    warning_values = [w.value for w in at.warning]
    matching = [v for v in warning_values if "Resolver escalation notes (review required):" in v]
    assert len(matching) == 1
    assert f"- {ESCALATION_NOTES[0]}" in matching[0]
    assert f"- {ESCALATION_NOTES[1]}" in matching[0]

    # Banner should be rendered above the collapsed category expanders, not hidden inside one.
    assert at.warning[0].proto.body == matching[0]
    assert run_id in at.caption[0].value


def test_fact_review_ui_omits_escalation_banner_when_notes_absent(tmp_path):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    storage.create_run("Clean Project", BASELINE, VALIDATION_REPORT)

    def _run_page():
        from src.review_ui import app as review_app

        review_app._render_fact_review_page()

    with patch("src.review_ui.app.get_review_storage", return_value=storage):
        at = AppTest.from_function(_run_page).run(timeout=30)

    assert not at.exception
    assert not any("Resolver escalation notes" in w.value for w in at.warning)
