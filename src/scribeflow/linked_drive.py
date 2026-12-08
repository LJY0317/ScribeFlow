"""Use the Google Drive credentials of the account selected by the MCP client."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass

from .drive_mcp import DriveMCP, DriveMCPError, MAX_DIRECT_MCP_BYTES, quote_query

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
JOB_TIMEOUT_SECONDS = 2700
MIN_TOKEN_SECONDS = JOB_TIMEOUT_SECONDS + 300
_DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{10,}")
_FOLDER = "application/vnd.google-apps.folder"


@dataclass(frozen=True, repr=False)
class DriveCredential:
    access_token: str
    expires_at: int
    connection_grant: str = ""
    owner: str = ""

    @classmethod
    def from_connection(cls, token):
        if DRIVE_SCOPE not in token.scopes:
            raise PermissionError("Reconnect this Google account and allow Google Drive access")
        from .cloud_grant import CONNECTION_CLAIM, valid_grant_key
        claims = getattr(token, "claims", {}) or {}
        key = claims.get(CONNECTION_CLAIM, "")
        owner = str(claims.get("sub") or "") if key else ""
        if key and (not valid_grant_key(key) or not owner):
            raise PermissionError("Invalid connection binding")
        return cls(token.token, int(token.expires_at or 0), key, owner)

    def seal(self, file_id: str) -> str:
        from cryptography.fernet import Fernet

        if self.expires_at - time.time() < MIN_TOKEN_SECONDS:
            raise PermissionError("Google Drive authorization is too close to expiry; reconnect and retry")
        from .cloud_grant import valid_grant_key
        if self.connection_grant and (not valid_grant_key(self.connection_grant) or not self.owner):
            raise PermissionError("Invalid connection binding")
        fields = [file_id, self.access_token, self.expires_at]
        if self.connection_grant:
            fields += [self.connection_grant, self.owner]
        payload = json.dumps(fields).encode()
        return Fernet(os.environ["SCRIBEFLOW_DRIVE_JOB_KEY"]).encrypt(payload).decode()

    @classmethod
    def open(cls, envelope: str, file_id: str):
        from cryptography.fernet import Fernet

        payload = Fernet(os.environ["SCRIBEFLOW_DRIVE_JOB_KEY"]).decrypt(envelope)
        from .cloud_grant import valid_grant_key
        fields = json.loads(payload)
        if not isinstance(fields, list) or len(fields) not in (3, 5):
            raise PermissionError("Invalid job authorization binding")
        bound_file, token, expires_at = fields[:3]
        key, owner = fields[3:] if len(fields) == 5 else ("", "")
        if len(fields) == 5 and (not valid_grant_key(key) or not isinstance(owner, str) or not owner):
            raise PermissionError("Invalid job authorization binding")
        if (bound_file != file_id or not isinstance(token, str) or not token
                or type(expires_at) is not int or expires_at - time.time() < JOB_TIMEOUT_SECONDS + 60):
            raise PermissionError("The job's Google Drive authorization is invalid or expires too soon")
        return cls(token, expires_at, key, owner)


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
