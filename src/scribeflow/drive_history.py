"""Read current, accessible Drive transcripts; no persistent history store."""

from __future__ import annotations

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .drive_mcp import DriveApprovalRequired, DriveMCPError, is_google_doc, quote_query
from .models import configured_model
from .provenance import can_upgrade_transcript, source_fingerprint, transcript_detail, transcript_model, transcript_run


# Name each type: Google silently omits text files when "mimeType contains 'text/'"
# is combined with another type by "or".
TEXT_QUERY = ("trashed = false and (mimeType = 'text/plain' or mimeType = 'text/markdown' or "
              "mimeType = 'application/vnd.google-apps.document')")
_SHA = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[A-Za-z0-9_-]{10,}")
_READERS = 5


def read_candidate(drive, record: dict) -> tuple[bytes, str] | None:
    """The one rule for every feature: a readable text with a ScribeFlow footer is a transcript."""
    if record.get("trashed"):
        return None
    data = drive.read_blob(record)
    try:
        sha = source_fingerprint(data.decode("utf-8-sig"))
    except UnicodeError:
        return None
    return (data, sha) if sha else None


def record_format(record: dict) -> str:
    if is_google_doc(record):
        return "google_doc"
    return "md" if Path(record["title"]).suffix.lower() == ".md" else "txt"


def transcript_title(record: dict) -> str:
    """Conversion to a Google Doc usually drops the extension of the original name."""
    title = record.get("title", "")
    if is_google_doc(record) and Path(title).suffix.lower() not in {".txt", ".md"}:
        return title + ".txt"
    return title


def can_upgrade_record(record: dict, text: str, model: str) -> bool:
    return not is_google_doc(record) and can_upgrade_transcript(text, model)


def find_moved_matches(drive, names: tuple[str, ...], sha: str, *, exclude=()) -> list[tuple[dict, bytes]]:
    """Exact names survive moves; indexed SHA can also find renamed results.

    Search hits are only candidates: the footer digest must match. The
    provider's full-text index may lag or omit a file; this is not a global
    guarantee against duplicate billing. Never treat a failed read as absence.
    """
    if not _SHA.fullmatch(sha):
        raise ValueError("Invalid source SHA-256")
    terms = ["title = " + quote_query(name) for name in names]
    terms.append("fullText contains " + quote_query(sha))
    matches = []
    for record in drive.search(TEXT_QUERY + " and (" + " or ".join(terms) + ")"):
        if record["id"] in exclude:
            continue
        candidate = read_candidate(drive, record)
        if candidate and candidate[1] == sha:
            matches.append((record, candidate[0]))
    return matches


def list_transcriptions(drive, *, page_token: str = "", scope: str = "accessible",
                        scan_all: bool = False, source_file_id: str = "",
                        source_sha256: str = "") -> dict:
    """One bounded page of candidates, verified against the existing footer.

    No transcript body, hint text, or provider response is returned. In the
    explicit full scan, an empty verified page can still have a next token.
    """
    if scope not in {"accessible", "owned"}:
        raise ValueError("Scope must be accessible or owned")
    if source_file_id and not _ID.fullmatch(source_file_id):
        raise ValueError("Invalid source Drive file ID")
    if source_sha256 and not _SHA.fullmatch(source_sha256):
        raise ValueError("Invalid source SHA-256")
    query = TEXT_QUERY
    if scope == "owned":
        query += " and owner = 'me'"
    if not scan_all:
        # With the type filter, Drive finds nothing for a term containing hyphens. Its parts
        # only select candidates; the recorded ID in the footer is compared exactly below.
        terms = [source_file_id.replace("-", " "), source_sha256] if source_file_id or source_sha256 else ["ScribeFlow"]
        query += " and (" + " or ".join("fullText contains " + quote_query(t) for t in terms if t) + ")"
    page = drive.search_page(query, page_token, page_size=20)
    items, seen = [], set()
    default_model = configured_model()
    unreadable = 0
    failures = Counter()
    records = list({record["id"]: record for record in page.get("files", [])}.values())
    # Each read starts one short CLI process; a bounded pool keeps an interactive
    # history page within the host's request timeout.
    with ThreadPoolExecutor(max_workers=_READERS) as pool:
        reads = [(record, pool.submit(read_candidate, drive, record)) for record in records]
    for record, read in reads:
        file_id = record["id"]
        seen.add(file_id)
        try:
            candidate = read.result()
        except DriveApprovalRequired:
            raise
        except DriveMCPError as exc:
            unreadable += 1
            # Only local, fixed error categories are returned; never the
            # provider's error body, file content or credential information.
            reason = exc.reason
            if reason not in {"provider_tool_error", "provider_internal_error", "invalid_response", "sdk_or_transport_error",
                              "workspace_cli_unavailable", "workspace_cli_transfer_error",
                              "invalid_metadata", "download_size_limit", "download_integrity_error"}:
                reason = "drive_error"
            failures[reason] += 1
            continue
        if not candidate:
            continue
        data, sha = candidate
        text = data.decode("utf-8-sig")
        run = transcript_run(text) or {}
        recorded_id = run.get("source_drive_file_id")
        recorded_id = recorded_id if isinstance(recorded_id, str) and _ID.fullmatch(recorded_id) else None
        if source_file_id or source_sha256:
            if not ((source_file_id and recorded_id == source_file_id)
                    or (source_sha256 and sha == source_sha256)):
                continue
        # Google MCP reports the time a file was shared with the requester,
        # not a general Boolean telling whether its owner shared it onward.
        # Missing metadata is unknown; never interpret it as a private file.
        shared_at = record.get("sharedWithMeTime")
        shared_at = shared_at if isinstance(shared_at, str) and shared_at else None
        shared_with_me = record.get("sharedWithMe")
        shared_with_me = True if shared_at else shared_with_me if isinstance(shared_with_me, bool) else None
        items.append({"transcript_file_id": file_id, "name": record.get("title"),
                      "url": f"https://drive.google.com/file/d/{file_id}/view",
                      "parent_id": record.get("parentId"), "owner": record.get("owner"),
                      "shared_with_me": shared_with_me, "shared_with_me_time": shared_at,
                      "shared_drive_id": record.get("sharedDriveId"),
                      "source_drive_file_id": recorded_id, "source_sha256": sha,
                      "model": transcript_model(text), "detail": transcript_detail(text),
                      "output_format": record_format(record),
                      "upgrade_candidate_model": default_model if can_upgrade_record(record, text, default_model) else None})
    return {"transcriptions": items, "scope": scope, "search_mode": "all_text" if scan_all else "indexed",
            "next_page_token": page.get("nextPageToken") or None,
            "incomplete_search": bool(page.get("incompleteSearch")),
            "unreadable_candidates": unreadable, "candidates_checked": len(seen),
            "page_verification": "incomplete" if unreadable or page.get("incompleteSearch") else "checked",
            "read_failure_reasons": dict(failures),
            "history_basis": "currently_accessible_verified_footer",
            "source_audio_verified": False,
            "absence_proven": False}
