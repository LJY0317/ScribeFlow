"""Local Google OAuth and read-only Drive inventory through the shared MCP client."""

from __future__ import annotations

import json
import hashlib
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .cache import download_workspace
from .drive_mcp import DriveMCP, DriveMCPError, quote_query
from .drive_transfer import LocalWorkspaceTransfer
from .engine import SUPPORTED_AUDIO_SUFFIXES
from .models import configured_model
from .provenance import can_upgrade_transcript, source_fingerprint, transcript_model


class LocalDriveCredential:
    """Use only an explicitly configured agentic authorized-user credential."""

    def __init__(self, path: Path | None = None):
        configured = os.environ.get("SCRIBEFLOW_DRIVE_CREDENTIALS")
        selected = path or (Path(configured).expanduser() if configured else
                            Path.home() / ".config" / "scribeflow" / "oauth" / "authorized-user.json")
        if not selected.is_file():
            raise ValueError("Authorize a Desktop client in the private ScribeFlow configuration directory, or set SCRIBEFLOW_DRIVE_CREDENTIALS.")
        if os.name != "nt" and selected.stat().st_mode & 0o077:
            raise PermissionError("The ScribeFlow OAuth credential file must be private (chmod 600).")
        try:
            from google.oauth2.credentials import Credentials
        except ImportError as exc:
            raise RuntimeError("Install scribeflow[drive] to use Google Drive.") from exc
        self.credentials = Credentials.from_authorized_user_file(str(selected))

    @property
    def access_token(self) -> str:
        from google.auth.transport.requests import Request

        if not self.credentials.valid:
            self.credentials.refresh(Request())
        return self.credentials.token


async def interactive_approval(message, response_type, params, context):
    """Present Google's actual offered options; never approve on behalf of an AI."""
    from fastmcp.client.elicitation import ElicitResult

    schema = params.model_dump(by_alias=True).get("requestedSchema", {})
    properties = schema.get("properties", {})
    choice = properties.get("approval_choice", {})
    values, labels = choice.get("enum", []), choice.get("enumNames", [])
    if not sys.stdin.isatty() or set(properties) != {"approval_choice"} or not values or len(values) != len(labels):
        return ElicitResult(action="decline")
    print(json.dumps(message, ensure_ascii=False), file=sys.stderr)
    for index, label in enumerate(labels, 1):
        print(f"{index}. {label}", file=sys.stderr)
    print("Select a choice (Enter to cancel): ", file=sys.stderr, end="", flush=True)
    try:
        selected = int(input()) - 1
    except (ValueError, EOFError):
        return ElicitResult(action="cancel")
    if not 0 <= selected < len(values):
        return ElicitResult(action="cancel")
    return ElicitResult(action="accept", content={"approval_choice": values[selected]})


def local_drive() -> DriveMCP:
    return DriveMCP(LocalDriveCredential(), elicitation_handler=interactive_approval,
                    binary_transfer=LocalWorkspaceTransfer.configured())


def folder_id(value: str) -> str:
    if value == "root" or re.fullmatch(r"[A-Za-z0-9_-]{10,}", value):
        return value
    url = urlsplit(value)
    if url.scheme == "https" and url.netloc == "drive.google.com":
        match = re.fullmatch(r"/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]{10,})/?", url.path)
        if match:
            return match.group(1)
    raise ValueError("Select a Drive folder ID, folder URL, or 'root'.")


def _verified_record(drive, record: dict) -> dict:
    fresh = drive.metadata(record["id"])
    if (fresh.get("trashed") or not fresh.get("etag")
            or any(fresh.get(k) != record.get(k) for k in ("id", "title", "parentId", "fileSize"))
            or (record.get("etag") and record["etag"] != fresh["etag"])):
        raise DriveMCPError("Drive inventory changed; scan again before verification")
    return fresh


def _verify_source(drive, record: dict) -> str:
    # Import lazily: pipeline uses this module for its ordinary Drive inventory.
    from .pipeline import cache_root

    fresh = _verified_record(drive, record)
    key = hashlib.sha256(("drive:" + fresh["id"]).encode()).hexdigest()
    with download_workspace(cache_root(), key) as private:
        digest = drive.download_to(fresh, private / "audio")
        _verified_record(drive, fresh)
    return digest


def scan_drive(folder: str, recursive: bool = False, limit: int = 50, *, include_models: bool = False,
               verify_existing: bool = False) -> dict:
    """Inventory metadata by default; explicitly verify a bounded number of audio pairs."""
    if not 1 <= limit <= 1000:
        raise ValueError("Scan limit must be between 1 and 1000")
    selected = folder_id(folder)
    drive = local_drive()
    parent_filter = quote_query(selected) + " in ancestors" if recursive else "parentId = " + quote_query(selected)
    entries = drive.search("trashed = false and " + parent_filter)
    transcripts = {}
    for record in entries:
        name = record.get("title", "")
        if (record.get("fileSize") is not None
                and record.get("mimeType") in {"text/plain", "text/markdown"}
                and Path(name).suffix.lower() in {".txt", ".md"}):
            transcripts.setdefault((record.get("parentId"), name), []).append(record)
    audio = sorted(
        (r for r in entries if r.get("fileSize") is not None
         and Path(r.get("title", "")).suffix.lower() in SUPPORTED_AUDIO_SUFFIXES),
        key=lambda r: (r.get("title", ""), r["id"]),
    )
    pending, unverified, recorded = [], [], []
    pending_count = unverified_count = verified_count = checked_audio = 0
    current_model = configured_model() if include_models and verify_existing else None
    for record in audio:
        name = record["title"]
        parent = record.get("parentId")
        stem = name[:-len(Path(name).suffix)]
        item = {"name": name, "drive_file_id": record["id"], "source": record.get("viewUrl") or
                f"https://drive.google.com/file/d/{record['id']}/view",
                "size_bytes": int(record["fileSize"])}
        matches = [candidate for ext in (".txt", ".md") for candidate in transcripts.get((parent, stem + ext), [])]
        if not matches:
            pending_count += 1
            if len(pending) < limit:
                pending.append(item)
            continue
        source_sha = None
        if verify_existing and checked_audio < limit:
            source_sha = _verify_source(drive, record)
            checked_audio += 1
        states = []
        for candidate in matches:
            data = ""
            if source_sha or (include_models and len(recorded) < limit):
                fresh = _verified_record(drive, candidate) if source_sha else candidate
                try:
                    data = drive.read_blob(fresh).decode("utf-8-sig")
                except UnicodeError:
                    pass  # Unverified text is never eligible for auto-upgrade.
                if source_sha:
                    _verified_record(drive, fresh)
            saved_sha = source_fingerprint(data)
            state = ("skipped_existing" if source_sha and source_sha == saved_sha
                     else "source_mismatch" if source_sha and saved_sha
                     else "unverified_existing")
            states.append(state)
            if include_models and len(recorded) < limit:
                recorded.append({**item, "transcript_drive_file_id": candidate["id"],
                                 "output_format": Path(candidate["title"]).suffix.lower()[1:],
                                 "status": state, "model": transcript_model(data),
                                 "recorded_source_sha256": saved_sha,
                                 "upgrade_candidate": bool(state == "skipped_existing" and len(matches) == 1
                                                           and can_upgrade_transcript(data, current_model))})
        if "skipped_existing" in states:
            verified_count += 1
        else:
            unverified_count += 1
            if len(unverified) < limit:
                unverified.append({**item, "status": "source_mismatch" if "source_mismatch" in states else "unverified_existing"})
    result = {"folder": selected, "total_audio": len(audio), "already_transcribed": verified_count,
              "unverified_count": unverified_count, "unverified": unverified,
              "untranscribed_count": pending_count, "untranscribed": pending,
              "verification": "bounded_sha256" if verify_existing else "metadata_only",
              "verified_audio_count": checked_audio}
    if include_models:
        counts = {}
        for entry in recorded:
            model = entry["model"]["model_id"] if entry["model"] else None
            counts[model] = counts.get(model, 0) + 1
        result.update(transcribed=recorded, model_counts=[{"model_id": k, "count": v} for k,v in counts.items()],
                      model_inventory_limited=True)
    return result
