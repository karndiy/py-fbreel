"""Minimal Google Drive client: service-account upload + range-aware media streaming.

Raw REST calls (not google-api-python-client) to keep the dependency footprint small: google-auth
supplies the service-account credentials and token refresh, requests does the HTTP work.

A service account has no storage quota of its own on a personal "My Drive" - the target folder
must live on a Shared Drive (or the service account must be a member of one), with the folder
shared to the service account's client_email as Editor. See the README for setup steps.
"""
import os
import re

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
SERVICE_ACCOUNT_FILE = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", os.path.join(DATA_DIR, "service_account.json"))

SCOPES = ["https://www.googleapis.com/auth/drive"]
API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"

FOLDER_ID_RE = re.compile(r"/folders/([a-zA-Z0-9_-]+)")


class DriveError(Exception):
    """Any Drive API failure (network, auth, quota, missing file, ...); message is shown/logged as-is."""


def extract_folder_id(value: str) -> str:
    """Folder ID from a 'drive.google.com/.../folders/<id>...' link, or the value itself if already an ID."""
    value = (value or "").strip()
    m = FOLDER_ID_RE.search(value)
    return m.group(1) if m else value


def service_account_info() -> dict | None:
    """Parsed service-account JSON key, or None if the key file is missing/unreadable."""
    try:
        import json
        with open(SERVICE_ACCOUNT_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def is_configured(folder_id: str) -> bool:
    return bool(folder_id) and service_account_info() is not None


_session: AuthorizedSession | None = None


def _authed_session() -> AuthorizedSession:
    global _session
    if _session is None:
        creds = service_account.Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
        _session = AuthorizedSession(creds)
    return _session


def upload_file(local_path: str, name: str, folder_id: str) -> dict:
    """Upload a local file to a Drive folder (resumable upload). Returns {'id', 'webViewLink'}."""
    try:
        session = _authed_session()
        start = session.post(
            f"{UPLOAD_API}/files?uploadType=resumable&fields=id,webViewLink&supportsAllDrives=true",
            json={"name": name, "parents": [folder_id]},
            headers={"Content-Type": "application/json; charset=UTF-8"},
            timeout=30,
        )
    except OSError as exc:
        raise DriveError(f"Couldn't reach Google Drive: {exc}") from exc
    if start.status_code != 200 or "Location" not in start.headers:
        raise DriveError(f"Couldn't start upload ({start.status_code}): {start.text[:300]}")
    upload_url = start.headers["Location"]
    size = os.path.getsize(local_path)
    with open(local_path, "rb") as f:
        put = session.put(upload_url, data=f, headers={"Content-Length": str(size)}, timeout=600)
    if put.status_code not in (200, 201):
        raise DriveError(f"Upload failed ({put.status_code}): {put.text[:300]}")
    return put.json()


def delete_file(file_id: str) -> None:
    session = _authed_session()
    resp = session.delete(f"{API}/files/{file_id}?supportsAllDrives=true", timeout=30)
    if resp.status_code not in (200, 204, 404):
        raise DriveError(f"Couldn't delete Drive file ({resp.status_code}): {resp.text[:300]}")


def media_response(file_id: str, range_header: str | None):
    """Stream a Drive file's bytes, forwarding the client's Range header so seeking works.

    Returns the underlying `requests` streaming response (status 200 or 206); the caller copies its
    status/headers/body into a Flask Response and must close() it once the body is fully read.
    """
    session = _authed_session()
    headers = {"Range": range_header} if range_header else {}
    try:
        resp = session.get(f"{API}/files/{file_id}?alt=media&supportsAllDrives=true",
                           headers=headers, stream=True, timeout=60)
    except OSError as exc:
        raise DriveError(f"Couldn't reach Google Drive: {exc}") from exc
    if resp.status_code == 404:
        resp.close()
        raise DriveError("File not found on Google Drive.")
    if resp.status_code not in (200, 206):
        resp.close()
        raise DriveError(f"Couldn't read file from Drive ({resp.status_code}).")
    return resp
