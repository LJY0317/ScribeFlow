"""Official Workspace CLI binary transfer using an explicitly authorized local profile.

No OAuth tokens, text contents, or inherited secret environment variables are
passed to the executable. The MCP account and selected blob are checked before
transfer, with an exact-size and ETag check after it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path


class DriveTransferError(RuntimeError):
    """A safe, content-free error for an unsuccessful official CLI transfer."""


class LocalWorkspaceTransfer:
    def __init__(self, executable: Path, profile: Path):
        self.executable = executable.expanduser().resolve()
        self.profile = profile.expanduser().resolve()

    @classmethod
    def configured(cls):
        base = Path.home() / ".config" / "scribeflow"
        executable = Path(os.environ.get("SCRIBEFLOW_GWSCLI_PATH") or base / "tools" / "gwscli")
        profile = Path(os.environ.get("SCRIBEFLOW_GWSCLI_HOME") or base / "gwscli-home")
        return cls(executable, profile)

    def _command(self, args: tuple[str, ...]) -> list[str]:
        return [str(self.executable), *args]

    def _run(self, *args: str, timeout: int = 45, capture: bool = True) -> bytes:
        if (not self.executable.is_file() or not os.access(self.executable, os.X_OK)
                or not self.profile.is_dir()):
            raise DriveTransferError("Install the official Workspace CLI and authorize its dedicated local profile.")
        # The CLI has its own cached OAuth login; do not inherit API keys or
        # unrelated credential environment settings from the transcription process.
        env = {"HOME": str(self.profile), "XDG_CONFIG_HOME": str(self.profile / ".config"),
               "PATH": os.defpath, "LANG": "C.UTF-8", "GWSCLI_TELEMETRY_ENABLED": "0"}
        if os.name == "nt":
            for name in ("SystemRoot", "WINDIR", "TEMP", "TMP"):
                if name in os.environ:
                    env[name] = os.environ[name]
        try:
            result = subprocess.run(self._command(args), env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=timeout, check=False, shell=False)
        except (OSError, subprocess.TimeoutExpired):
            raise DriveTransferError("Official Workspace CLI transfer could not complete.") from None
        if result.returncode:
            raise DriveTransferError("Official Workspace CLI operation failed; check local authentication and access.")
        return result.stdout or b""

    def _metadata(self, file_id: str) -> dict:
        try:
            data = json.loads(self._run("drive", "get_file_metadata", "--fileId=" + file_id,
                                        "--excludeContentSnippets"))
        except (ValueError, TypeError):
            raise DriveTransferError("Invalid official CLI metadata response.") from None
        if not isinstance(data, dict):
            raise DriveTransferError("Invalid official CLI metadata response.")
        return data

    def download(self, drive, record: dict, destination: Path) -> str:
        file_id = record.get("id", "")
        if not isinstance(file_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{10,}", file_id):
            raise DriveTransferError("A valid Drive file ID is required.")
        try:
            size = int(record["fileSize"])
            if size < 0 or not record.get("etag") or record.get("trashed"):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise DriveTransferError("Exact source size and ETag are required.") from None
        if destination.exists() or destination.is_symlink():
            raise DriveTransferError("Refusing to overwrite a local file during transfer.")
        mcp_root = drive.metadata("root")
        cli_root = self._metadata("root")
        if (not mcp_root.get("id") or not mcp_root.get("owner")
                or cli_root.get("id") != mcp_root["id"]
                or cli_root.get("owner") != mcp_root["owner"]):
            raise DriveTransferError("Workspace CLI and MCP must be authorized to the same Google account.")
        before = self._metadata(file_id)
        if (before.get("id") != file_id or before.get("etag") != record["etag"]
                or str(before.get("fileSize")) != str(size) or before.get("trashed")):
            raise DriveTransferError("Source metadata changed before transfer.")
        # The caller owns a private working directory. Stage the CLI output in
        # another private directory; incomplete or unverified data never reaches
        # the transcription engine.
        with tempfile.TemporaryDirectory(prefix=".transfer-", dir=destination.parent) as directory:
            temporary = Path(directory) / "blob"
            self._run("drive", "download_file_content", "--fileId=" + file_id,
                      "--destinationPath=" + str(temporary), timeout=600, capture=False)
            if temporary.is_symlink() or not temporary.is_file() or temporary.stat().st_size != size:
                raise DriveTransferError("Downloaded byte count does not match source metadata.")
            digest = hashlib.sha256()
            with temporary.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            after = drive.metadata(file_id)
            if (after.get("id") != file_id or after.get("etag") != record["etag"]
                    or str(after.get("fileSize")) != str(size) or after.get("trashed")):
                raise DriveTransferError("Source changed during transfer.")
            temporary.chmod(0o600)
            os.link(temporary, destination)
        return digest.hexdigest()
