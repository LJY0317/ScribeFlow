"""File downloads through Google's official Workspace CLI.

The CLI receives the connection's own access token, so every linked account
uses the same path without a second login, stored profile or account mapping.
The token is passed only in the child environment, never in arguments or files.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import threading
from contextlib import nullcontext
from pathlib import Path

# ScribeFlow transcripts are text. Do not load an arbitrarily large candidate.
# The Gateway keeps temporary files in its 512 MiB of memory, so take turns.
MAX_TRANSCRIPT_BYTES = 30_000_000
_text_lock = threading.Lock()
_MAX_CLI_BYTES = 64 * 1024 * 1024
_FILE_ID = re.compile(r"[A-Za-z0-9_-]{10,}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_install_lock = threading.Lock()
_installed: Path | None = None


class DriveTransferError(RuntimeError):
    """A safe, content-free error for an unsuccessful official CLI transfer."""

    def __init__(self, message: str, *, reason: str = "workspace_cli_transfer_error"):
        super().__init__(message)
        self.reason = reason


def _unavailable(message: str) -> DriveTransferError:
    return DriveTransferError(message, reason="workspace_cli_unavailable")


def cli_object(project: str, sha256: str) -> tuple[str, str]:
    """Private bucket and immutable object name of one reviewed Linux release."""
    if not project or not _SHA256.fullmatch(sha256):
        raise ValueError("A project and the reviewed Workspace CLI SHA-256 are required")
    return f"{project}-scribeflow-tools", f"gwscli/linux-x86_64/{sha256}"


def _reviewed_cli() -> Path:
    """Copy the deployment's reviewed CLI once per process.

    Google publishes only a mutable latest-version URL. Reading our own verified
    copy keeps a new upstream release from stopping an existing deployment. The
    expected hash comes from the deployment, not from the storage bucket.
    """
    global _installed
    with _install_lock:
        if _installed is not None and _installed.is_file():
            return _installed
        expected = os.environ.get("SCRIBEFLOW_GWSCLI_SHA256", "")
        try:
            bucket, name = cli_object(os.environ.get("GOOGLE_CLOUD_PROJECT", ""), expected)
        except ValueError:
            raise _unavailable("Configure the reviewed Workspace CLI release for this deployment") from None
        from urllib.parse import quote
        from google.auth import default
        from google.auth.transport.requests import AuthorizedSession

        path = Path(tempfile.mkdtemp(prefix="scribeflow-cli-")) / "gwscli"
        digest, count = hashlib.sha256(), 0
        try:
            credentials, _ = default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
            url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quote(name, safe='')}?alt=media"
            with AuthorizedSession(credentials) as session, session.get(url, stream=True, timeout=30) as response:
                response.raise_for_status()
                with path.open("xb") as output:
                    for block in response.iter_content(1024 * 1024):
                        count += len(block)
                        if count > _MAX_CLI_BYTES:
                            raise ValueError("Unexpected size")
                        digest.update(block)
                        output.write(block)
            if digest.hexdigest() != expected:
                raise ValueError("Unexpected content")
            path.chmod(0o500)
        except Exception:
            path.unlink(missing_ok=True)
            path.parent.rmdir()
            raise _unavailable("The reviewed Workspace CLI release could not be verified") from None
        _installed = path
        return path


def _executable() -> Path:
    if os.environ.get("SCRIBEFLOW_CLOUD_MODE") or os.environ.get("SCRIBEFLOW_GWSCLI_SHA256"):
        return _reviewed_cli()
    path = Path(os.environ.get("SCRIBEFLOW_GWSCLI_PATH")
                or Path.home() / ".config" / "scribeflow" / "tools" / "gwscli").expanduser().resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise _unavailable("Install the official Google Workspace CLI (1.0.24 or later) for ScribeFlow.")
    return path


def _size(record: dict) -> int:
    try:
        size = int(record["fileSize"])
        if size < 0:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise DriveTransferError("An exact file size is required.", reason="invalid_metadata") from None
    return size


class WorkspaceTransfer:
    """Download blobs for the account that owns the DriveMCP connection."""

    def __init__(self, *, capacity_check=None):
        self.capacity_check = capacity_check

    @staticmethod
    def _fetch(drive, file_id: str, target: Path, size: int, *, timeout: int) -> None:
        if not isinstance(file_id, str) or not _FILE_ID.fullmatch(file_id):
            raise DriveTransferError("A valid Drive file ID is required.")
        executable = _executable()
        # A private empty home prevents use of any other cached CLI login.
        with tempfile.TemporaryDirectory(prefix=".gwscli-", dir=target.parent) as home:
            # Do not inherit provider keys or unrelated Google credentials.
            env = {"HOME": home, "XDG_CONFIG_HOME": home, "PATH": os.defpath, "LANG": "C.UTF-8",
                   "GWSCLI_TELEMETRY_ENABLED": "0", "GWSCLI_OAUTH_TOKEN": drive.credential.access_token}
            if os.name == "nt":
                env["USERPROFILE"] = home
                env.update({name: os.environ[name] for name in ("SystemRoot", "WINDIR", "TEMP", "TMP")
                            if name in os.environ})
            try:
                result = subprocess.run(
                    [str(executable), "drive", "download_file_content", "--fileId=" + file_id,
                     "--destinationPath=" + str(target)],
                    env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=timeout, check=False, shell=False)
            except (OSError, subprocess.TimeoutExpired):
                raise DriveTransferError("Official Workspace CLI transfer could not complete.") from None
        if result.returncode:
            raise DriveTransferError("Official Workspace CLI download failed; check the connection and file access.")
        if target.is_symlink() or not target.is_file() or target.stat().st_size != size:
            raise DriveTransferError("Downloaded byte count does not match Drive metadata.",
                                     reason="download_integrity_error")

    def download(self, drive, record: dict, destination: Path) -> str:
        """Publish an exact source version to destination and return its SHA-256."""
        size = _size(record)
        if not record.get("etag") or record.get("trashed"):
            raise DriveTransferError("An exact, non-trashed source version is required.", reason="invalid_metadata")
        if destination.exists() or destination.is_symlink():
            raise DriveTransferError("Refusing to overwrite a local file during transfer.")
        if self.capacity_check is not None:
            self.capacity_check(size)
        # Incomplete or unverified data never reaches the transcription engine.
        with tempfile.TemporaryDirectory(prefix=".transfer-", dir=destination.parent) as directory:
            temporary = Path(directory) / "blob"
            self._fetch(drive, record.get("id", ""), temporary, size,
                        timeout=max(600, size // 2_000_000))
            digest = hashlib.sha256()
            with temporary.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            after = drive.metadata(record["id"])
            if after.get("etag") != record["etag"] or after.get("trashed"):
                raise DriveTransferError("Source changed during transfer.")
            temporary.chmod(0o600)
            os.link(temporary, destination)
        return digest.hexdigest()

    def read_blob(self, drive, record: dict) -> bytes:
        """Read one bounded text candidate; callers verify its recorded footer."""
        size = _size(record)
        if size > MAX_TRANSCRIPT_BYTES:
            raise DriveTransferError("The text file is too large to be a transcript.", reason="download_size_limit")
        with _text_lock if size > 5_000_000 else nullcontext(), tempfile.TemporaryDirectory(prefix="scribeflow-text-") as directory:
            target = Path(directory) / "body"
            self._fetch(drive, record.get("id", ""), target, size, timeout=60)
            return target.read_bytes()
