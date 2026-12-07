#!/usr/bin/env python3
"""Opt-in live Drive MCP contract probe; never calls a transcription model.

Use an authorized-user credential file issued to an agentic OAuth client.
Credentials stay on this machine. Writes require an explicit test folder,
and only the uniquely named fixture created by this run is trashed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from scribeflow.drive_mcp import DriveMCP, DriveMCPError
from scribeflow.drive_lookup import LocalDriveCredential, interactive_approval


def require(condition: bool, message: str) -> None:
    if not condition:
        raise DriveMCPError(message)


def probe(drive: DriveMCP, file_id: str, *, download: bool, max_bytes: int,
          test_folder: str | None) -> dict:
    start = time.monotonic()
    record = drive.metadata(file_id)
    result = {"metadata": "ok", "has_etag": bool(record.get("etag"))}
    if download:
        size = int(record["fileSize"])
        require(0 <= size <= max_bytes, "Selected file exceeds the explicit download limit")
        with tempfile.TemporaryDirectory(prefix="scribeflow-mcp-probe-") as directory:
            path = Path(directory) / "download"
            drive.download_to(record, path)
            require(path.stat().st_size == size, "Unexpected downloaded size")
        result.update(download="ok", downloaded_bytes=size)
    if test_folder:
        name = f"scribeflow-mcp-probe-{uuid4().hex}.md"
        # Never retry a create whose response is uncertain. Report the unique
        # fixture name so an operator can find and trash it if needed.
        print(f"Temporary Drive fixture: {name}", file=sys.stderr)
        created = drive.create_text(test_folder, name, b"# probe\n", "text/markdown")
        fixture_id = created["id"]
        try:
            current = drive.metadata(fixture_id)
            require(drive.read_blob(current) == b"# probe\n", "Create/read mismatch")
            revised = drive.replace_text(current, b"# revised probe\n", "text/markdown")
            require(revised["id"] == fixture_id, "File ID changed on revision")
            require(drive.read_blob(drive.metadata(fixture_id)) == b"# revised probe\n", "Revision/read mismatch")
            result.update(create="ok", revision="ok", same_file_id=True)
        finally:
            drive.call("trash_file", {"fileId": fixture_id})
            result["fixture_trashed"] = True
    result["elapsed_seconds"] = round(time.monotonic() - start, 3)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path, required=True, help="Local agentic authorized-user JSON file")
    parser.add_argument("--file-id", required=True)
    parser.add_argument("--download", action="store_true", help="Download only the selected file into a temporary directory")
    parser.add_argument("--max-mib", type=int, default=32, help="Explicit maximum download size in MiB")
    parser.add_argument("--test-write-folder", help="Opt in to creating, revising and trashing one temporary fixture here")
    args = parser.parse_args()
    if args.max_mib <= 0:
        parser.error("--max-mib must be positive")
    try:
        drive = DriveMCP(LocalDriveCredential(args.credentials), elicitation_handler=interactive_approval)
        result = probe(drive, args.file_id, download=args.download, max_bytes=args.max_mib * 1024**2,
                       test_folder=args.test_write_folder)
    except Exception as exc:
        print(json.dumps({"ok": False, "error_type": type(exc).__name__}), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
