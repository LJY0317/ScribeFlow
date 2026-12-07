"""Opt-in candidate for official CLI audio transfer in an isolated Cloud Run Job.

Google documents external short-lived OAuth authentication via --oauth_token.
That flag necessarily exposes the token to the process's own OS process list.
Only enable after reviewing the dedicated single-container Job and validating
the real credential flow. Never call this adapter from an AI host or shell.
The public ScribeFlow image does not redistribute Google's executable.
"""

from __future__ import annotations

import hashlib
import os
import platform
import sys
import time
import urllib.request
from pathlib import Path

from .drive_transfer import DriveTransferError, LocalWorkspaceTransfer

CLI_URL = "https://dl.google.com/workspace-cli/linux/gwscli"
CLI_SIZE = 11_673_751
CLI_SHA256 = "443a4905c521df18484805fe6e789c02abf79435b4ac8fea3219eb3a3115b1d5"
# Conservative staging ceiling for a 2 GiB memory-backed Job filesystem.
MAX_CLOUD_AUDIO_BYTES = 256 * 1024 * 1024


def remote_transfer_enabled() -> bool:
    value = os.environ.get("SCRIBEFLOW_REMOTE_TRANSFER", "")
    if value not in ("", "official-cli"):
        raise ValueError("Invalid remote transfer configuration")
    return value == "official-cli"


def _require_isolated_job() -> None:
    if (sys.platform != "linux" or platform.machine() not in ("x86_64", "AMD64")
            or os.geteuid() == 0 or not os.environ.get("CLOUD_RUN_JOB")
            or not os.environ.get("CLOUD_RUN_EXECUTION")
            or os.environ.get("CLOUD_RUN_TASK_COUNT") != "1"
            or os.environ.get("CLOUD_RUN_TASK_INDEX") != "0"
            or os.environ.get("CLOUD_RUN_TASK_ATTEMPT") != "0"):
        raise DriveTransferError("Official remote transfer requires a dedicated non-root single-task Cloud Run Job")


def _install_cli(path: Path) -> None:
    """Fetch only the reviewed official binary; reject a changed release."""
    digest = hashlib.sha256()
    count = 0
    try:
        with urllib.request.urlopen(CLI_URL, timeout=30) as response:
            if response.geturl() != CLI_URL:
                raise DriveTransferError("Unexpected official CLI download origin")
            with path.open("xb") as destination:
                while block := response.read(1024 * 1024):
                    count += len(block)
                    if count > CLI_SIZE:
                        raise DriveTransferError("Official CLI binary size changed")
                    digest.update(block)
                    destination.write(block)
        if count != CLI_SIZE or digest.hexdigest() != CLI_SHA256:
            raise DriveTransferError("Official CLI release changed; review it before enabling transfer")
        path.chmod(0o500)
    except (OSError, ValueError):
        raise DriveTransferError("Official CLI installation failed") from None


class CloudWorkspaceTransfer(LocalWorkspaceTransfer):
    def __init__(self, credential, file_id: str, private: Path):
        _require_isolated_job()
        self.credential = credential
        self.file_id = file_id
        private = private.resolve()
        profile = private / "workspace-cli"
        profile.mkdir(mode=0o700)
        super().__init__(profile / "gwscli", profile)
        self.private = private
        self._installed = False

    def _command(self, args: tuple[str, ...]) -> list[str]:
        # Never accept a caller-supplied command, token, destination or scope.
        # Only the bound source and the read-only root identity check are used.
        if args[:2] == ("drive", "get_file_metadata"):
            allowed = args in (("drive", "get_file_metadata", "--fileId=root", "--excludeContentSnippets"),
                               ("drive", "get_file_metadata", "--fileId=" + self.file_id, "--excludeContentSnippets"))
        elif args[:3] == ("drive", "download_file_content", "--fileId=" + self.file_id) and len(args) == 4:
            prefix = "--destinationPath="
            destination = Path(args[3][len(prefix):])
            allowed = args[3].startswith(prefix) and destination.is_absolute() and destination.resolve().is_relative_to(self.private)
        else:
            allowed = False
        if not allowed:
            raise DriveTransferError("Unexpected official CLI operation")
        if self.credential.expires_at - time.time() < 60:
            raise DriveTransferError("The job authorization is too close to expiry")
        # Construct only inside the trusted Job. No shell, no environment
        # inheritance, no command logging, and no persistent CLI login.
        return [str(self.executable), "--oauth_token=" + self.credential.access_token, *args]

    def download(self, drive, record: dict, destination: Path) -> str:
        _require_isolated_job()
        if drive.credential is not self.credential or record.get("id") != self.file_id:
            raise DriveTransferError("Official CLI transfer does not match the authorized job source")
        try:
            size = int(record["fileSize"])
        except (KeyError, ValueError, TypeError):
            raise DriveTransferError("Missing source size") from None
        if not 0 < size <= MAX_CLOUD_AUDIO_BYTES:
            raise DriveTransferError("Recording exceeds the reviewed Cloud Run input size limit")
        if not destination.resolve().is_relative_to(self.private):
            raise DriveTransferError("Download destination is outside the private job directory")
        if not self._installed:
            # Disable core dumps before handling a credential in a child process.
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            _install_cli(self.executable)
            self._installed = True
        return super().download(drive, record, destination)
