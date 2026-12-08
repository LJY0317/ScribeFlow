"""Official CLI audio transfer with a separately authorized native profile.

Only the bound source is downloaded, using the same account/version checks as
local transfer. Native profile updates are serialized across Cloud Run Jobs.
The public ScribeFlow image does not redistribute Google's executable.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import logging
import os
import platform
import re
import sys
import time
import urllib.request
from pathlib import Path

from .cloud_dedup import FirestoreJobClaims
from .cloud_storage import check_source_capacity
from .drive_transfer import DriveTransferError, LocalWorkspaceTransfer

logger = logging.getLogger(__name__)
PROFILE_CLAIM = "workspace_cli_profile"
_EXECUTION = re.compile(r"projects/[a-z][a-z0-9-]{2,62}/locations/[a-z]+-[a-z]+[0-9]+/jobs/[a-z][a-z0-9-]{2,62}/executions/[a-z][a-z0-9-]{2,127}")

CLI_URL = "https://dl.google.com/workspace-cli/linux/gwscli"
CLI_SIZE = 11_673_751
CLI_SHA256 = "443a4905c521df18484805fe6e789c02abf79435b4ac8fea3219eb3a3115b1d5"


def remote_transfer_enabled() -> bool:
    value = os.environ.get("SCRIBEFLOW_REMOTE_TRANSFER", "")
    if value not in ("", "official-cli"):
        raise ValueError("Invalid remote transfer configuration")
    return value == "official-cli"


def configured_native_profiles() -> dict[str, Path]:
    """Bind each explicitly enrolled Google subject to its own private profile.

    Only an operator-specified directory below the dedicated profile mount is
    accepted. Unenrolled accounts retain official direct-MCP downloads.
    Never select or inspect another account's native profile.
    """
    if not remote_transfer_enabled():
        return {}
    try:
        entries = json.loads(os.environ["SCRIBEFLOW_GWSCLI_PROFILES"])
        if (not isinstance(entries, dict) or not entries
                or any(not isinstance(subject, str)
                       or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", subject)
                       or not isinstance(directory, str)
                       or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", directory)
                       for subject, directory in entries.items())
                or len(set(entries.values())) != len(entries)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("Configure distinct native CLI profiles for the enrolled Google accounts") from None
    return {subject: Path("/profile") / directory for subject, directory in entries.items()}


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


def _execution_resource() -> str:
    resource = (
        f"projects/{os.environ.get('GOOGLE_CLOUD_PROJECT', '')}"
        f"/locations/{os.environ.get('SCRIBEFLOW_REGION', '')}"
        f"/jobs/{os.environ.get('CLOUD_RUN_JOB', '')}"
        f"/executions/{os.environ.get('CLOUD_RUN_EXECUTION', '')}"
    )
    if not _EXECUTION.fullmatch(resource):
        raise DriveTransferError("Missing native CLI execution identity")
    return resource


def _completed_execution(session, execution: str, project: str) -> bool:
    if not _EXECUTION.fullmatch(execution) or not execution.startswith(f"projects/{project}/"):
        return False
    # A missing response, inaccessible execution, or a mere elapsed time is
    # not evidence that another process has stopped using the native profile.
    response = session.request("GET", "https://run.googleapis.com/v2/" + execution, timeout=20)
    if response.status_code != 200:
        return False
    result = response.json()
    return result.get("name") == execution and bool(result.get("completionTime"))


@contextmanager
def _profile_claim(claims, session, execution: str, project: str, key: str = PROFILE_CLAIM):
    """Use Firestore CAS; reclaim only a demonstrably terminal execution."""
    now = int(time.time())
    claim = claims.create(key, now, owner=execution)
    if claim is None:
        previous = claims.read(key)
        if previous:
            holder = previous.get("fields", {}).get("owner", {}).get("stringValue", "")
            if holder != execution and _completed_execution(session, holder, project):
                claim = claims.reset(key, previous, now, owner=execution)
    if claim is None:
        raise DriveTransferError("Native Workspace CLI profile is busy; retry after the other transfer finishes")
    try:
        yield
    finally:
        try:
            claims.delete(key, claim)
        except Exception as exc:
            # Do not lose a verified transfer or obscure its original error.
            # The next execution can reclaim the exact lock after this Job ends.
            logger.warning("Native CLI profile claim release unavailable (%s)", type(exc).__name__)


@contextmanager
def _lock_native_profile(profile: Path):
    from google.auth import default
    from google.auth.transport.requests import AuthorizedSession

    execution = _execution_resource()
    project = os.environ["GOOGLE_CLOUD_PROJECT"]
    credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as session:
        key = PROFILE_CLAIM + "_" + hashlib.sha256(str(profile).encode()).hexdigest()
        with _profile_claim(FirestoreJobClaims(project, session), session, execution, project, key):
            yield


class CloudWorkspaceTransfer(LocalWorkspaceTransfer):
    def __init__(self, credential, file_id: str, private: Path, profile: Path):
        _require_isolated_job()
        self.credential = credential
        self.file_id = file_id
        self.private = private.resolve()
        if not profile.is_absolute() or not profile.is_dir() or profile.resolve() != profile:
            raise DriveTransferError("Configure the existing private native Workspace CLI profile mount")
        profile = profile.resolve()
        if profile.is_relative_to(self.private) or self.private.is_relative_to(profile):
            raise DriveTransferError("Native CLI profile must be separate from the job workspace")
        cli_dir = self.private / "workspace-cli"
        cli_dir.mkdir(mode=0o700)
        super().__init__(cli_dir / "gwscli", profile)
        self._installed = False

    def _command(self, args: tuple[str, ...]) -> list[str]:
        # Only the bound source and the read-only root identity check are used.
        # The CLI handles its own native authorization and refresh internally.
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
        return super()._command(args)

    def download(self, drive, record: dict, destination: Path) -> str:
        _require_isolated_job()
        if drive.credential is not self.credential or record.get("id") != self.file_id:
            raise DriveTransferError("Official CLI transfer does not match the authorized job source")
        try:
            size = int(record["fileSize"])
        except (KeyError, ValueError, TypeError):
            raise DriveTransferError("Missing source size") from None
        if not destination.resolve().is_relative_to(self.private):
            raise DriveTransferError("Download destination is outside the private job directory")
        check_source_capacity(self.private, size)
        if not self._installed:
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            _install_cli(self.executable)
            self._installed = True
        with _lock_native_profile(self.profile):
            return super().download(drive, record, destination)
