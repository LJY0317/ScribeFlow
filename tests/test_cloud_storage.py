"""Storage contracts, without a live Cloud Run deployment or credentials."""

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scribeflow.cloud_storage import (WORKSPACE_RESERVE_BYTES, check_source_capacity,
                                      disk_root, job_workspace)
from scribeflow.drive_transfer import DriveTransferError


class CloudStorageTests(unittest.TestCase):
    def test_only_real_configured_ext4_mount_is_accepted(self):
        root = Path("/scratch")
        with patch.dict(os.environ, {"SCRIBEFLOW_SCRATCH_DIR": str(root)}, clear=True), \
             patch.object(Path, "is_dir", return_value=True), \
             patch.object(Path, "resolve", return_value=root), \
             patch("os.access", return_value=True), patch.object(Path, "read_text") as mounts:
            mounts.return_value = "1 0 8:0 / /scratch rw - ext4 /dev/disk rw\n"
            self.assertEqual(disk_root(), root)
            for data in ("1 0 0:1 / /scratch rw - tmpfs tmpfs rw\n",
                         "1 0 8:0 / /elsewhere rw - ext4 /dev/disk rw\n", "malformed"):
                mounts.return_value = data
                with self.assertRaises(DriveTransferError):
                    disk_root()
            os.environ["SCRIBEFLOW_SCRATCH_DIR"] = "/tmp"
            with self.assertRaises(DriveTransferError):
                disk_root()

    def test_capacity_holds_one_source_and_the_working_reserve(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            private = root / "job"
            private.mkdir()
            size = 768 * 1024**2
            with patch("scribeflow.cloud_storage.disk_root", return_value=root), \
                 patch("shutil.disk_usage", return_value=SimpleNamespace(free=size+WORKSPACE_RESERVE_BYTES)) as usage:
                check_source_capacity(private, size)
                with self.assertRaises(DriveTransferError):
                    check_source_capacity(private, size + 1)
                with self.assertRaises(DriveTransferError):
                    check_source_capacity(private, 0)
                with self.assertRaises(DriveTransferError):
                    check_source_capacity(root.parent, size)
                self.assertEqual(usage.call_count, 2)

    def test_workspace_redirects_nested_tempfiles_and_restores_environment_on_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with patch.dict(os.environ, {"SCRIBEFLOW_SCRATCH_DIR": "/scratch", "TMPDIR": "/previous"}, clear=True), \
                 patch("scribeflow.cloud_storage.disk_root", return_value=root):
                previous = tempfile.tempdir
                with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                    with job_workspace() as private:
                        self.assertEqual(private.parent, root)
                        self.assertEqual(private.stat().st_mode & 0o777, 0o700)
                        self.assertEqual(os.environ["TMPDIR"], str(private))
                        with tempfile.TemporaryDirectory() as scratch:
                            self.assertEqual(Path(scratch).parent, private)
                        raise RuntimeError("synthetic failure")
                self.assertFalse(private.exists())
                self.assertEqual(tempfile.tempdir, previous)
                self.assertEqual(os.environ["TMPDIR"], "/previous")

    def test_bad_config_fails_before_allocating_workspace(self):
        with patch.dict(os.environ, {"SCRIBEFLOW_SCRATCH_DIR": "/tmp"}, clear=True), \
             patch("tempfile.TemporaryDirectory") as allocate:
            with self.assertRaises(DriveTransferError):
                with job_workspace():
                    self.fail("must not fall back to memory-backed storage")
            allocate.assert_not_called()
