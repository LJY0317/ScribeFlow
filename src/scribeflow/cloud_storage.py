"""Private per-job storage on an explicitly configured Cloud Run disk.

Never mistake the ordinary memory-backed container filesystem for a disk.
This module does not alter the audio engine or its upload-size policy.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import tempfile

from .drive_transfer import DriveTransferError

SCRATCH_DIR = Path("/scratch")
# Room beside the source for a video's extracted sound, one upload piece, the
# CLI and transcript data. Pieces are rendered and released one at a time.
WORKSPACE_RESERVE_BYTES = 512 * 1024 * 1024
# What the default 10 GiB disk and the job time limit can hold.
MAX_SOURCE_BYTES = 9_000_000_000


def disk_root() -> Path:
    """Fail closed unless the configured directory is a real ext4 mount."""
    configured = os.environ.get("SCRIBEFLOW_SCRATCH_DIR", "")
    if configured != str(SCRATCH_DIR):
        raise DriveTransferError("Remote large-file transfer requires a configured Cloud Run scratch disk")
    try:
        if not SCRATCH_DIR.is_dir() or SCRATCH_DIR.resolve(strict=True) != SCRATCH_DIR:
            raise ValueError
        mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
        filesystems = [right.split()[0] for left, right in
                       (line.split(" - ", 1) for line in mounts.splitlines())
                       if left.split()[4] == str(SCRATCH_DIR)]
        if filesystems != ["ext4"] or not os.access(SCRATCH_DIR, os.W_OK | os.X_OK):
            raise ValueError
    except (OSError, ValueError, IndexError):
        raise DriveTransferError("Cloud Run scratch disk is missing, invalid or not writable") from None
    return SCRATCH_DIR


def check_source_capacity(private: Path, size: int) -> None:
    """Budget for the source and the working reserve."""
    root = disk_root()
    if not private.resolve(strict=True).is_relative_to(root):
        raise DriveTransferError("Job workspace is outside the configured scratch disk")
    if size <= 0:
        raise DriveTransferError("Recording must have a positive byte count")
    try:
        free = shutil.disk_usage(private).free
    except OSError:
        raise DriveTransferError("Cannot measure Cloud Run scratch disk capacity") from None
    if size + WORKSPACE_RESERVE_BYTES > free:
        raise DriveTransferError("Recording exceeds available Cloud Run scratch space; increase the disk allocation",
                                 reason="scratch_capacity")


@contextmanager
def job_workspace():
    """Place all temporary engine and transfer data in one private directory."""
    root = disk_root() if os.environ.get("SCRIBEFLOW_SCRATCH_DIR") else None
    with tempfile.TemporaryDirectory(prefix="scribeflow-cloud-", dir=root) as directory:
        private = Path(directory)
        previous_tmp = os.environ.get("TMPDIR")
        previous_tempdir = tempfile.tempdir
        # The single-task worker owns this process. The unchanged audio engine
        # uses tempfile.TemporaryDirectory for split preflight; route that too.
        os.environ["TMPDIR"] = str(private)
        tempfile.tempdir = str(private)
        try:
            yield private
        finally:
            tempfile.tempdir = previous_tempdir
            if previous_tmp is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = previous_tmp
