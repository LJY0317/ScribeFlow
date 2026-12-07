import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scribeflow.drive_transfer import LocalWorkspaceTransfer, DriveTransferError


class LocalTransferTests(unittest.TestCase):
    def setUp(self):
        self.data = b"synthetic binary data"
        self.root = {"id": "root_account", "owner": "owner@example.test"}
        self.record = {"id": "audio_file_1234567890", "etag": "etag-1", "fileSize": str(len(self.data))}
        self.drive = Mock()
        self.drive.metadata.side_effect = [self.root, self.record]
        self.transfer = LocalWorkspaceTransfer(Path("/fake/gwscli"), Path("/fake/profile"))

    def test_checks_account_source_size_and_etag(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.transfer, "_metadata", side_effect=[self.root, self.record]), patch.object(self.transfer, "_run") as run:
            def download(*args, **kwargs):
                path = Path(args[-1].split("=", 1)[1])
                path.write_bytes(self.data)
            run.side_effect = download
            path = Path(directory) / "output"
            self.assertEqual(self.transfer.download(self.drive, self.record, path), hashlib.sha256(self.data).hexdigest())
            self.assertEqual(path.read_bytes(), self.data)
            self.assertEqual(list(Path(directory).iterdir()), [path])
            self.assertEqual([c.args for c in self.drive.metadata.call_args_list], [("root",), (self.record["id"],)])
            self.assertFalse(run.call_args.kwargs["capture"])

    def test_mismatched_account_never_downloads(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.transfer, "_metadata", return_value={**self.root, "id": "other"}), patch.object(self.transfer, "_run") as run:
            with self.assertRaises(DriveTransferError):
                self.transfer.download(self.drive, self.record, Path(directory) / "output")
            run.assert_not_called()

    def test_incomplete_or_changed_download_is_not_published(self):
        for short in (True, False):
            self.drive.metadata.side_effect = [self.root, {**self.record, "etag": "changed"}]
            with tempfile.TemporaryDirectory() as directory, patch.object(self.transfer, "_metadata", side_effect=[self.root, self.record]), patch.object(self.transfer, "_run") as run:
                def download(*args, **kwargs):
                    Path(args[-1].split("=", 1)[1]).write_bytes(b"x" if short else self.data)
                run.side_effect = download
                with self.assertRaises(DriveTransferError):
                    self.transfer.download(self.drive, self.record, Path(directory) / "output")
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_cli_inherits_no_application_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            exe = Path(directory) / "cli"
            exe.touch(mode=0o700)
            t = LocalWorkspaceTransfer(exe, Path(directory))
            with patch.dict("os.environ", {"OPENAI_API_KEY": "not-for-cli", "GOOGLE_APPLICATION_CREDENTIALS": "not-for-cli"}), patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=b"{}")) as run:
                t._run("drive", "get_file_metadata", "--fileId=root")
                self.assertNotIn("OPENAI_API_KEY", run.call_args.kwargs["env"])
                self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", run.call_args.kwargs["env"])
                self.assertEqual(run.call_args.kwargs["env"]["HOME"], str(Path(directory).resolve()))
