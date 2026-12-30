"""Unit and UI tests for DEL-01: Google Drive native-format artifact export."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
import httplib2
import pytest
from streamlit.testing.v1 import AppTest

from src.config import AppConfig
from src.core.models import ProjectStartupCharter, StartupKitBaseline
from src.core.outputs import RunResult
from src.review_storage.local import LocalReviewStorage
from src.review_ui.generate import _render_results
from src.storage.drive_client import (
    DRIVE_SCOPES,
    DRIVE_TOKEN_URI,
    DriveUploadResult,
    extract_folder_id,
    format_drive_error,
    get_drive_credentials,
    is_drive_configured,
    is_drive_convertible,
    upload_bytes_to_drive,
    upload_file_to_drive,
)

APP_FILE = str(Path(__file__).parent.parent / "src" / "review_ui" / "app.py")


def _make_mock_drive_service(created_response=None):
    service = MagicMock()
    execute = service.files.return_value.create.return_value.execute
    execute.return_value = created_response or {
        "id": "drive-file-123",
        "name": "Converted Artifact",
        "mimeType": "application/vnd.google-apps.document",
        "webViewLink": "https://docs.google.com/document/d/drive-file-123/edit",
    }
    return service


def _create_generated_run(storage: LocalReviewStorage) -> str:
    baseline = StartupKitBaseline(
        project_name="Acme Drive Export Test",
        charter=ProjectStartupCharter(client_name="Acme Corp"),
    )
    run_id = storage.create_run(
        project_name=baseline.project_name,
        baseline=baseline.model_dump(mode="json"),
        validation_report={},
    )
    storage.update_status(run_id, "approved", if_state="pending_review")
    storage.update_status(run_id, "generated", if_state="approved")

    run_dir = storage._run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "Acme_Scope_Baseline_Fixed_Bid.docx").write_bytes(b"docx-payload")
    (run_dir / "Acme_Project_Delivery_Workbook.xlsx").write_bytes(b"xlsx-payload")
    (run_dir / "Acme_Client_Kickoff_Deck.pptx").write_bytes(b"pptx-payload")
    (run_dir / "Acme_Client_Kickoff_Deck.trace.json").write_bytes(b'{"entries": []}')
    return run_id


@pytest.mark.parametrize(
    "filename,expected_stem,expected_src_mime,expected_target_mime",
    [
        (
            "Acme_Scope_Baseline_Fixed_Bid.docx",
            "Acme_Scope_Baseline_Fixed_Bid",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.google-apps.document",
        ),
        (
            "Acme_Project_Delivery_Workbook.xlsx",
            "Acme_Project_Delivery_Workbook",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.google-apps.spreadsheet",
        ),
        (
            "Acme_Client_Kickoff_Deck.pptx",
            "Acme_Client_Kickoff_Deck",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "application/vnd.google-apps.presentation",
        ),
    ],
)
def test_upload_converts_all_three_office_types_to_native_google_format(
    filename, expected_stem, expected_src_mime, expected_target_mime
):
    service = _make_mock_drive_service(
        {
            "id": "file-id-1",
            "name": expected_stem,
            "mimeType": expected_target_mime,
            "webViewLink": "https://drive.google.com/open?id=file-id-1",
        }
    )

    result = upload_bytes_to_drive(
        file_bytes=b"binary-content",
        filename=filename,
        folder_id="folder-abc-123",
        service=service,
    )

    create_kwargs = service.files.return_value.create.call_args.kwargs
    assert create_kwargs["body"] == {
        "name": expected_stem,
        "mimeType": expected_target_mime,
        "parents": ["folder-abc-123"],
    }
    assert create_kwargs["media_body"].mimetype() == expected_src_mime
    assert create_kwargs["supportsAllDrives"] is True
    assert result.file_id == "file-id-1"
    assert result.mime_type == expected_target_mime
    assert result.web_view_link == "https://drive.google.com/open?id=file-id-1"


def test_upload_file_to_drive_reads_existing_disk_file(tmp_path):
    docx_path = tmp_path / "Sample_Kit.docx"
    docx_path.write_bytes(b"on-disk-docx-bytes")
    service = _make_mock_drive_service()

    result = upload_file_to_drive(docx_path, folder_id="folder-xyz", service=service)
    media = service.files.return_value.create.call_args.kwargs["media_body"]
    assert media._fd.getvalue() == b"on-disk-docx-bytes"
    assert result.file_id == "drive-file-123"

    with pytest.raises(FileNotFoundError):
        upload_file_to_drive(tmp_path / "missing.docx", folder_id="folder-xyz", service=service)


def test_extract_folder_id_handles_raw_id_and_urls():
    assert extract_folder_id("  1AbCdEf_123-xyz  ") == "1AbCdEf_123-xyz"
    assert extract_folder_id("https://drive.google.com/drive/folders/1AbCdEf_123?usp=sharing") == "1AbCdEf_123"
    assert extract_folder_id("https://drive.google.com/drive/u/0/folders/9ZzYyXx") == "9ZzYyXx"
    assert extract_folder_id("   ") == ""


def test_non_convertible_file_rejected():
    assert is_drive_convertible("report.docx") is True
    assert is_drive_convertible("workbook.xlsx") is True
    assert is_drive_convertible("deck.pptx") is True
    assert is_drive_convertible("deck.trace.json") is False

    service = _make_mock_drive_service()
    with pytest.raises(ValueError, match="Unsupported file type"):
        upload_bytes_to_drive(b"{}", "deck.trace.json", "folder-123", service=service)
    service.files.return_value.create.assert_not_called()


def test_get_drive_credentials_builds_oauth_creds_and_validates_missing(monkeypatch):
    for var in ("DRIVE_EXPORT_REFRESH_TOKEN", "DRIVE_EXPORT_CLIENT_ID", "DRIVE_EXPORT_CLIENT_SECRET"):
        monkeypatch.delenv(var, raising=False)

    empty_cfg = AppConfig(
        drive_export_refresh_token="",
        drive_export_client_id="",
        drive_export_client_secret="",
    )
    assert is_drive_configured(app_config=empty_cfg) is False
    with pytest.raises(ValueError, match="DRIVE_EXPORT_REFRESH_TOKEN"):
        get_drive_credentials(app_config=empty_cfg)

    cfg = AppConfig(
        drive_export_refresh_token="rt-secret",
        drive_export_client_id="cid-secret",
        drive_export_client_secret="csec-secret",
    )
    assert is_drive_configured(app_config=cfg) is True
    creds = get_drive_credentials(app_config=cfg)
    assert creds.refresh_token == "rt-secret"
    assert creds.client_id == "cid-secret"
    assert creds.client_secret == "csec-secret"
    assert creds.token_uri == DRIVE_TOKEN_URI
    assert creds.scopes == DRIVE_SCOPES


def test_format_drive_error_handles_invalid_folder_and_revoked_token():
    err_404 = HttpError(httplib2.Response({"status": 404}), b'{"error": "notFound"}')
    assert "not found" in format_drive_error(err_404).lower()

    err_403 = HttpError(httplib2.Response({"status": 403}), b'{"error": "forbidden"}')
    assert "permission denied" in format_drive_error(err_403).lower()

    err_revoked = RefreshError("invalid_grant: Token has been expired or revoked.")
    assert "expired or revoked" in format_drive_error(err_revoked).lower()


def test_generate_page_downloads_untouched_when_drive_not_used(tmp_path):
    kit_file = tmp_path / "Acme_Startup_Kit.docx"
    kit_file.write_bytes(b"kit-bytes")

    def _run_render(kit_path_str: str):
        from pathlib import Path
        from src.core.outputs import RunResult
        from src.review_ui.generate import _render_results as render_fn

        render_fn(RunResult(kit_path=Path(kit_path_str), readiness_score=95.0, primary_provider="anthropic"))

    with patch("src.storage.drive_client.upload_bytes_to_drive") as mock_upload:
        at = AppTest.from_function(_run_render, args=(str(kit_file),), default_timeout=10).run()
        assert not at.exception
        assert len(at.download_button) == 1
        assert "Acme_Startup_Kit.docx" in at.download_button[0].label
        assert mock_upload.call_count == 0


def test_fact_review_drive_save_success_and_trace_excluded(tmp_path, monkeypatch):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    monkeypatch.setattr("src.review_storage.get_review_storage", lambda: storage)
    run_id = _create_generated_run(storage)

    mock_result = DriveUploadResult(
        file_id="gdoc-999",
        name="Acme_Scope_Baseline_Fixed_Bid",
        mime_type="application/vnd.google-apps.document",
        web_view_link="https://docs.google.com/document/d/gdoc-999/edit",
    )

    with patch("src.storage.drive_client.upload_bytes_to_drive", return_value=mock_result) as mock_upload:
        at = AppTest.from_file(APP_FILE, default_timeout=10).run()
        at.radio(key="app_page_selector").set_value("Fact Review").run()
        at.selectbox(key="fact_review_run_selector").set_value(run_id).run()
        assert not at.exception

        folder_key = f"fact_review::{run_id}::drive_folder_id"
        save_key = f"fact_review::{run_id}::drive_save::Acme_Scope_Baseline_Fixed_Bid.docx"
        trace_save_key = f"fact_review::{run_id}::drive_save::Acme_Client_Kickoff_Deck.trace.json"

        assert all(b.key != trace_save_key for b in at.button)

        at.text_input(key=folder_key).input("https://drive.google.com/drive/folders/folder-777").run()
        at.button(key=save_key).click().run()
        assert not at.exception

        mock_upload.assert_called_once_with(
            file_bytes=b"docx-payload",
            filename="Acme_Scope_Baseline_Fixed_Bid.docx",
            folder_id="folder-777",
        )
        assert any("https://docs.google.com/document/d/gdoc-999/edit" in s.value for s in at.success)
        assert len(at.download_button) == 3


def test_fact_review_drive_save_failure_does_not_block_downloads(tmp_path, monkeypatch):
    storage = LocalReviewStorage(base_dir=tmp_path / "review_queue")
    monkeypatch.setattr("src.review_storage.get_review_storage", lambda: storage)
    run_id = _create_generated_run(storage)

    err_revoked = RefreshError("invalid_grant: Token has been expired or revoked.")
    with patch("src.storage.drive_client.upload_bytes_to_drive", side_effect=err_revoked):
        at = AppTest.from_file(APP_FILE, default_timeout=10).run()
        at.radio(key="app_page_selector").set_value("Fact Review").run()
        at.selectbox(key="fact_review_run_selector").set_value(run_id).run()
        assert not at.exception

        folder_key = f"fact_review::{run_id}::drive_folder_id"
        save_key = f"fact_review::{run_id}::drive_save::Acme_Project_Delivery_Workbook.xlsx"

        at.text_input(key=folder_key).input("bad-folder-id").run()
        at.button(key=save_key).click().run()

        assert not at.exception
        assert any("expired or revoked" in e.value.lower() for e in at.error)
        download_labels = [db.label for db in at.download_button]
        assert any("Acme_Scope_Baseline_Fixed_Bid.docx" in lbl for lbl in download_labels)
        assert any("Acme_Project_Delivery_Workbook.xlsx" in lbl for lbl in download_labels)
        assert any("Acme_Client_Kickoff_Deck.pptx" in lbl for lbl in download_labels)
