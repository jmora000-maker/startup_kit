"""Google Drive native-format export client (DEL-01).

Uploads already-generated Office artifacts (.docx, .xlsx, .pptx) into a
user-specified Toptal Google Workspace Drive folder, converting them on upload
to native Google Docs / Sheets / Slides using the provisioned shared OAuth
credentials stored in Secret Manager.
"""

from dataclasses import dataclass
import io
import os
from pathlib import Path
import re
from typing import Any, Dict, Optional, Tuple, Union

from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

from src.config import AppConfig, config

DRIVE_TOKEN_URI = "https://oauth2.googleapis.com/token"
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]

# Mapping of lowercase file extension -> (source Office MIME type, target native Google MIME type)
NATIVE_DRIVE_MIME_TYPES: Dict[str, Tuple[str, str]] = {
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.google-apps.document",
    ),
    ".xlsx": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.google-apps.spreadsheet",
    ),
    ".pptx": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.google-apps.presentation",
    ),
}

_FOLDER_URL_RE = re.compile(r"/folders/([A-Za-z0-9_-]+)")


@dataclass(frozen=True)
class DriveUploadResult:
    """Metadata returned after a successful Drive upload with native conversion."""

    file_id: str
    name: str
    mime_type: str
    web_view_link: str


def extract_folder_id(raw_value: str) -> str:
    """Return a clean Drive folder ID from either a raw ID or a Drive folder URL."""
    cleaned = (raw_value or "").strip()
    if not cleaned:
        return ""
    match = _FOLDER_URL_RE.search(cleaned)
    if match:
        return match.group(1)
    return cleaned


def get_drive_mime_mapping(filename: str) -> Optional[Tuple[str, str]]:
    """Return (source_mime, target_google_mime) for convertible Office files, else None."""
    ext = Path(filename).suffix.lower()
    return NATIVE_DRIVE_MIME_TYPES.get(ext)


def is_drive_convertible(filename: str) -> bool:
    """Return True if the filename has an extension convertible to native Google format."""
    return get_drive_mime_mapping(filename) is not None


def _resolve_oauth_values(
    refresh_token: Optional[str] = None,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    app_config: Optional[AppConfig] = None,
) -> Tuple[str, str, str]:
    cfg = app_config or config
    rt = (refresh_token if refresh_token is not None else (os.getenv("DRIVE_EXPORT_REFRESH_TOKEN") or cfg.drive_export_refresh_token)).strip()
    cid = (client_id if client_id is not None else (os.getenv("DRIVE_EXPORT_CLIENT_ID") or cfg.drive_export_client_id)).strip()
    csec = (client_secret if client_secret is not None else (os.getenv("DRIVE_EXPORT_CLIENT_SECRET") or cfg.drive_export_client_secret)).strip()
    return rt, cid, csec


def is_drive_configured(app_config: Optional[AppConfig] = None) -> bool:
    """Return True when all three shared Drive OAuth secrets are available."""
    rt, cid, csec = _resolve_oauth_values(app_config=app_config)
    return bool(rt and cid and csec)


def get_drive_credentials(
    refresh_token: Optional[str] = None,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    app_config: Optional[AppConfig] = None,
) -> Credentials:
    """Build Google OAuth2 credentials from Secret Manager-backed env vars."""
    rt, cid, csec = _resolve_oauth_values(
        refresh_token=refresh_token,
        client_id=client_id,
        client_secret=client_secret,
        app_config=app_config,
    )
    missing = []
    if not rt:
        missing.append("DRIVE_EXPORT_REFRESH_TOKEN")
    if not cid:
        missing.append("DRIVE_EXPORT_CLIENT_ID")
    if not csec:
        missing.append("DRIVE_EXPORT_CLIENT_SECRET")
    if missing:
        raise ValueError(
            "Google Drive export is not configured; missing environment variable(s): "
            + ", ".join(missing)
        )
    return Credentials(
        token=None,
        refresh_token=rt,
        token_uri=DRIVE_TOKEN_URI,
        client_id=cid,
        client_secret=csec,
        scopes=DRIVE_SCOPES,
    )


def get_drive_service(credentials: Optional[Credentials] = None) -> Any:
    """Build and return the Google Drive v3 API service client."""
    creds = credentials or get_drive_credentials()
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def upload_bytes_to_drive(
    file_bytes: bytes,
    filename: str,
    folder_id: str,
    service: Optional[Any] = None,
) -> DriveUploadResult:
    """Upload Office file bytes to a Drive folder, converting to native Doc/Sheet/Slides."""
    clean_folder_id = extract_folder_id(folder_id)
    if not clean_folder_id:
        raise ValueError("Target Google Drive folder ID is required.")

    clean_filename = Path(filename).name
    mime_mapping = get_drive_mime_mapping(clean_filename)
    if mime_mapping is None:
        supported = ", ".join(sorted(NATIVE_DRIVE_MIME_TYPES.keys()))
        raise ValueError(
            f"Unsupported file type for native Google Drive conversion: '{clean_filename}' "
            f"(supported: {supported})."
        )

    source_mime, target_mime = mime_mapping
    native_title = Path(clean_filename).stem
    svc = service or get_drive_service()

    file_metadata = {
        "name": native_title,
        "mimeType": target_mime,
        "parents": [clean_folder_id],
    }
    media = MediaIoBaseUpload(
        io.BytesIO(file_bytes),
        mimetype=source_mime,
        resumable=True,
    )
    created = (
        svc.files()
        .create(
            body=file_metadata,
            media_body=media,
            fields="id, name, mimeType, webViewLink",
            supportsAllDrives=True,
        )
        .execute()
    )
    file_id = created.get("id", "")
    return DriveUploadResult(
        file_id=file_id,
        name=created.get("name", native_title),
        mime_type=created.get("mimeType", target_mime),
        web_view_link=created.get("webViewLink", f"https://drive.google.com/open?id={file_id}" if file_id else ""),
    )


def upload_file_to_drive(
    local_file_path: Union[str, Path],
    folder_id: str,
    filename: Optional[str] = None,
    service: Optional[Any] = None,
) -> DriveUploadResult:
    """Read an already-generated local Office file and upload it to Google Drive in native format."""
    local_path = Path(local_file_path)
    if not local_path.is_file():
        raise FileNotFoundError(f"Local artifact file not found: {local_path}")
    return upload_bytes_to_drive(
        file_bytes=local_path.read_bytes(),
        filename=filename or local_path.name,
        folder_id=folder_id,
        service=service,
    )


def format_drive_error(exc: Exception) -> str:
    """Return a clear, user-facing error message for common Drive export failures."""
    if isinstance(exc, RefreshError):
        return (
            "Google Drive authorization failed (token expired or revoked). "
            "Re-authorize and update the drive-export-refresh-token secret."
        )
    if isinstance(exc, HttpError):
        status = getattr(exc.resp, "status", None)
        if status == 404:
            return (
                "Target Google Drive folder was not found or is not accessible "
                "with the shared Drive export account."
            )
        if status == 403:
            return (
                "Permission denied for the target Google Drive folder. "
                "Confirm the folder is inside the Toptal Workspace and shared with the export account."
            )
        if status == 401:
            return (
                "Google Drive authentication failed (401). "
                "Check the shared Drive export OAuth credentials."
            )
        return f"Google Drive API error (HTTP {status}): {exc}"
    return str(exc)
