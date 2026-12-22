import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from scribeflow import drive_transfer
from scribeflow.drive_transfer import DriveTransferError, WorkspaceTransfer


class WorkspaceTransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = b"synthetic binary data"
        self.record = {"id": "audio_file_1234567890", "etag": "etag-1", "fileSize": str(len(self.data))}
        self.drive = Mock(credential=SimpleNamespace(access_token="connection-token"))
        self.drive.metadata.return_value = self.record
        self.transfer = WorkspaceTransfer()
        cli = patch.object(drive_transfer, "_executable", return_value=Path("/fake/gwscli"))
        cli.start()
        self.addCleanup(cli.stop)

    def cli(self, data=None, returncode=0):
        def run(command, **kwargs):
            if data is not None:
                Path(command[-1].split("=", 1)[1]).write_bytes(data)
            return SimpleNamespace(returncode=returncode)
        return patch("subprocess.run", side_effect=run)

    def test_download_uses_only_the_connection_token_and_leaves_nothing_else(self):
        output = self.root / "output"
        with self.cli(self.data) as run, patch.dict("os.environ", {
                "OPENAI_API_KEY": "not-for-cli", "GOOGLE_APPLICATION_CREDENTIALS": "not-for-cli"}):
            self.assertEqual(self.transfer.download(self.drive, self.record, output),
                             hashlib.sha256(self.data).hexdigest())
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["GWSCLI_OAUTH_TOKEN"], "connection-token")
        self.assertNotIn("connection-token", " ".join(run.call_args.args[0]))
        self.assertNotIn("not-for-cli", env.values())
        self.assertNotEqual(env["HOME"], str(Path.home()))
        self.assertEqual(output.read_bytes(), self.data)
        self.assertEqual(list(self.root.iterdir()), [output])

    def test_failed_incomplete_or_changed_download_is_not_published(self):
        cases = ((self.data, 1, self.record), (b"x", 0, self.record), (None, 0, self.record),
                 (self.data, 0, {**self.record, "etag": "changed"}), (self.data, 0, {**self.record, "trashed": True}))
        for data, code, after in cases:
            self.drive.metadata.return_value = after
            with self.subTest(data=data, code=code, after=after), self.cli(data, code):
                with self.assertRaises(DriveTransferError):
                    self.transfer.download(self.drive, self.record, self.root / "output")
                self.assertEqual(list(self.root.iterdir()), [])

    def test_capacity_is_checked_before_the_cli_starts(self):
        check = Mock(side_effect=DriveTransferError("full", reason="scratch_capacity"))
        with self.cli(self.data) as run, self.assertRaises(DriveTransferError):
            WorkspaceTransfer(capacity_check=check).download(self.drive, self.record, self.root / "output")
        check.assert_called_once_with(len(self.data))
        run.assert_not_called()

    def test_text_read_is_exact_and_bounded(self):
        with self.cli(self.data):
            self.assertEqual(self.transfer.read_blob(self.drive, self.record), self.data)
        with self.cli(self.data) as run:
            with self.assertRaises(DriveTransferError) as caught:
                self.transfer.read_blob(self.drive, {**self.record, "fileSize": "10000001"})
            self.assertEqual(caught.exception.reason, "download_size_limit")
            with self.assertRaises(DriveTransferError):
                self.transfer.read_blob(self.drive, {**self.record, "id": "../unsafe/file/id"})
            run.assert_not_called()


class ReviewedCliTests(unittest.TestCase):
    def setUp(self):
        self.data = b"reviewed cli"
        self.env = {"SCRIBEFLOW_CLOUD_MODE": "gateway", "GOOGLE_CLOUD_PROJECT": "example-project",
                    "SCRIBEFLOW_GWSCLI_SHA256": hashlib.sha256(self.data).hexdigest()}
        for item in (patch.object(drive_transfer, "_installed", None), patch.dict(os.environ, self.env),
                     patch("google.auth.default", return_value=(object(), None))):
            item.start()
            self.addCleanup(item.stop)

    def storage(self, data):
        session = MagicMock()
        session.__enter__.return_value = session
        session.get.side_effect = lambda *a, **k: MagicMock(
            __enter__=lambda s: SimpleNamespace(raise_for_status=lambda: None,
                                                iter_content=lambda n: iter(lambda b=io.BytesIO(data): b.read(n), b"")))
        return patch("google.auth.transport.requests.AuthorizedSession", return_value=session), session

    def test_private_copy_is_verified_and_fetched_once(self):
        patched, session = self.storage(self.data)
        with patched:
            path = drive_transfer._executable()
            self.addCleanup(lambda: (path.unlink(), path.parent.rmdir()))
            self.assertEqual(drive_transfer._executable(), path)
        self.assertEqual(path.read_bytes(), self.data)
        self.assertTrue(os.access(path, os.X_OK))
        session.get.assert_called_once()
        url = session.get.call_args.args[0]
        self.assertIn("/b/example-project-scribeflow-tools/o/gwscli%2Flinux-x86_64%2F", url)

    def test_altered_or_unconfigured_cli_is_never_run(self):
        patched, _ = self.storage(b"altered")
        with patched, self.assertRaises(DriveTransferError) as caught:
            drive_transfer._executable()
        self.assertEqual(caught.exception.reason, "workspace_cli_unavailable")
        with patch.dict(os.environ, {"SCRIBEFLOW_GWSCLI_SHA256": ""}), self.assertRaises(DriveTransferError):
            drive_transfer._executable()


if __name__ == "__main__":
    unittest.main()
