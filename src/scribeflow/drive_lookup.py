"""Local Google OAuth and read-only Drive inventory through the shared MCP client."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .drive_mcp import DriveMCP, quote_query
from .drive_transfer import LocalWorkspaceTransfer
from .engine import SUPPORTED_AUDIO_SUFFIXES
from .provenance import source_fingerprint, transcript_model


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


def scan_drive(folder: str, recursive: bool = False, limit: int = 50, *, include_models: bool = False) -> dict:
    """Inventory eligible metadata; never bulk-download audio merely to check hashes."""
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
    pending_count = unverified_count = 0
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
        unverified_count += 1
        if len(unverified) < limit:
            unverified.append({**item, "status": "unverified_existing"})
        if include_models:
            for candidate in matches:
                if len(recorded) >= limit:
                    break
                data = drive.read_blob(candidate).decode("utf-8-sig")
                recorded.append({**item, "transcript_drive_file_id": candidate["id"],
                                 "output_format": Path(candidate["title"]).suffix.lower()[1:],
                                 "status": "unverified_existing", "model": transcript_model(data),
                                 "recorded_source_sha256": source_fingerprint(data),
                                 "upgrade_candidate": False})
    result = {"folder": selected, "total_audio": len(audio), "already_transcribed": 0,
              "unverified_count": unverified_count, "unverified": unverified,
              "untranscribed_count": pending_count, "untranscribed": pending,
              "verification": "metadata_only"}
    if include_models:
        counts = {}
        for entry in recorded:
            model = entry["model"]["model_id"] if entry["model"] else None
            counts[model] = counts.get(model, 0) + 1
        result.update(transcribed=recorded, model_counts=[{"model_id": k, "count": v} for k,v in counts.items()],
                      model_inventory_limited=True)
    return result
