"""Use the Google Drive credentials of the account selected by the MCP client."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass

from .drive_mcp import DriveMCP, DriveMCPError, MAX_DIRECT_MCP_BYTES, quote_query

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
JOB_TIMEOUT_SECONDS = 2700
MIN_TOKEN_SECONDS = JOB_TIMEOUT_SECONDS + 300
_DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{10,}")
_FOLDER = "application/vnd.google-apps.folder"


@dataclass(frozen=True, repr=False)
class DriveCredential:
    access_token: str
    expires_at: int

    @classmethod
    def from_connection(cls, token, *, read_only: bool = False):
        expected = DRIVE_READONLY_SCOPE if read_only else DRIVE_SCOPE
        if expected not in token.scopes:
            raise PermissionError("Reconnect this Google account and allow Google Drive access")
        if read_only and any(scope.startswith("https://www.googleapis.com/auth/drive") and scope != DRIVE_READONLY_SCOPE
                             for scope in token.scopes):
            raise PermissionError("The download-only verification must use a read-only Drive grant")
        return cls(token.token, int(token.expires_at or 0))

    def seal(self, file_id: str) -> str:
        from cryptography.fernet import Fernet

        if self.expires_at - time.time() < MIN_TOKEN_SECONDS:
            raise PermissionError("Google Drive authorization is too close to expiry; reconnect and retry")
        payload = json.dumps([file_id, self.access_token, self.expires_at]).encode()
        return Fernet(os.environ["SCRIBEFLOW_DRIVE_JOB_KEY"]).encrypt(payload).decode()

    @classmethod
    def open(cls, envelope: str, file_id: str):
        from cryptography.fernet import Fernet

        payload = Fernet(os.environ["SCRIBEFLOW_DRIVE_JOB_KEY"]).decrypt(envelope)
        bound_file, token, expires_at = json.loads(payload)
        if bound_file != file_id or expires_at - time.time() < JOB_TIMEOUT_SECONDS + 60:
            raise PermissionError("The job's Google Drive authorization is invalid or expires too soon")
        return cls(token, expires_at)


def search_files(
    credential: DriveCredential, name: str = "", page_token: str = "", drive_id: str = "",
    *, include_shared_drives: bool = True,
) -> dict:
    """One official MCP result page; do not silently fall back to REST."""
    if drive_id and not _DRIVE_ID.fullmatch(drive_id):
        raise ValueError("Invalid shared drive ID")
    query = "trashed = false"
    if name:
        query += " and title contains " + quote_query(name)
    if drive_id:
        query += " and " + quote_query(drive_id) + " in ancestors"
    page = DriveMCP(credential).search_page(query, page_token)
    if not include_shared_drives and not drive_id:
        page["files"] = [f for f in page.get("files", []) if not f.get("sharedDriveId")]
    return page


def list_shared_drives(credential: DriveCredential, page_token: str = "") -> dict:
    return DriveMCP(credential).list_shared_drives(page_token)


def can_add_to_folder(record: dict) -> bool:
    return (record.get("mimeType") == _FOLDER and not record.get("trashed")
            and bool(record.get("capabilities", {}).get("canAddChildren")))


def check_file(credential: DriveCredential, file_id: str, *, max_audio_bytes: int | None = MAX_DIRECT_MCP_BYTES) -> dict:
    """Report metadata eligibility, not a guarantee of content download."""
    if not _DRIVE_ID.fullmatch(file_id):
        raise ValueError("A valid Google Drive file ID is required")
    drive = DriveMCP(credential)
    record = drive.metadata(file_id)
    if record.get("trashed") or record.get("mimeType") == _FOLDER:
        raise ValueError("Select a non-trashed recording")
    try:
        size = int(record["fileSize"])
        if size < 0:
            size = None
    except (KeyError, ValueError, TypeError):
        size = None
    parent_id = record.get("parentId")
    parent = {}
    if parent_id:
        try:
            parent = drive.metadata(parent_id)
        except DriveMCPError:
            pass
    return {
        "id": record["id"], "name": record["title"], "parent_id": parent_id,
        "drive_id": record.get("sharedDriveId"),
        "can_download": size is not None and size > 0 and (max_audio_bytes is None or size <= max_audio_bytes),
        "size_bytes": size,
        "download_blocker": ("mcp_size_limit" if max_audio_bytes == MAX_DIRECT_MCP_BYTES else "cloud_input_size_limit") if size is not None and max_audio_bytes is not None and size > max_audio_bytes else None,
        "capacity_check_required": max_audio_bytes is None,
        "download_verified": False,
        "can_save_transcript": can_add_to_folder(parent),
    }
