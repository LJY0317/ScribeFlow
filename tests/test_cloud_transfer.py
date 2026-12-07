"""Official CLI remote candidate tests; only synthetic credentials, no real subprocess auth."""

import hashlib
import io
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scribeflow.cloud_transfer import (CLI_URL, CloudWorkspaceTransfer,
    _install_cli, _require_isolated_job, remote_transfer_enabled)
from scribeflow.drive_transfer import DriveTransferError


class CloudTransferTests(unittest.TestCase):
    def setUp(self):
        self.private = Path(tempfile.mkdtemp()).resolve()
        import shutil
        self.addCleanup(shutil.rmtree, self.private)
        self.credential = SimpleNamespace(access_token="synthetic-token-not-a-real-secret", expires_at=time.time() + 3600)
        self.file_id = "recording_" + "a" * 25
        self.root = {"id": "root-a", "owner": "owner@example.test"}
        self.data = b"synthetic recording"
        self.record = {"id": self.file_id, "fileSize": str(len(self.data)), "etag": "version-a"}
        self.drive = Mock(credential=self.credential)
        self.drive.metadata.side_effect = [self.root, self.record]

    def test_runtime_gate_requires_non_root_single_cloud_task(self):
        env = {"CLOUD_RUN_JOB": "job", "CLOUD_RUN_EXECUTION": "execution", "CLOUD_RUN_TASK_COUNT": "1",
               "CLOUD_RUN_TASK_INDEX": "0", "CLOUD_RUN_TASK_ATTEMPT": "0"}
        with patch("sys.platform", "linux"), patch("platform.machine", return_value="x86_64"), patch("os.geteuid", return_value=1000):
            with patch.dict(os.environ, env, clear=True):
                _require_isolated_job()
            for key in env:
                with self.subTest(key=key), patch.dict(os.environ, {**env, key: ""}, clear=True):
                    with self.assertRaises(DriveTransferError):
                        _require_isolated_job()
            with patch("os.geteuid", return_value=0), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(DriveTransferError):
                    _require_isolated_job()

    def test_staging_flag_defaults_off_and_rejects_unknown_values(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(remote_transfer_enabled())
        with patch.dict(os.environ, {"SCRIBEFLOW_REMOTE_TRANSFER": "official-cli"}):
            self.assertTrue(remote_transfer_enabled())
        with patch.dict(os.environ, {"SCRIBEFLOW_REMOTE_TRANSFER": "anything-else"}):
            with self.assertRaises(ValueError):
                remote_transfer_enabled()

    def test_downloaded_cli_is_verified_before_execution(self):
        data = b"fake executable"
        def response(content, origin=CLI_URL):
            stream = io.BytesIO(content)
            stream.geturl = lambda: origin
            return stream
        with patch("scribeflow.cloud_transfer.CLI_SIZE", len(data)), patch("scribeflow.cloud_transfer.CLI_SHA256", hashlib.sha256(data).hexdigest()):
            good = self.private / "good"
            with patch("urllib.request.urlopen", return_value=response(data)):
                _install_cli(good)
            self.assertEqual(good.read_bytes(), data)
            self.assertEqual(good.stat().st_mode & 0o777, 0o500)
            for index, content in enumerate((b"x" * len(data), data + b"x")):
                dest = self.private / f"bad-{index}"
                with patch("urllib.request.urlopen", return_value=response(content)):
                    with self.assertRaises(DriveTransferError):
                        _install_cli(dest)
                self.assertFalse(dest.stat().st_mode & 0o111)
            with patch("urllib.request.urlopen", return_value=response(data, "https://other.example.test/cli")):
                with self.assertRaises(DriveTransferError):
                    _install_cli(self.private / "redirect")

    def test_full_shared_download_only_uses_synthetic_credential_and_exact_source(self):
        with patch("scribeflow.cloud_transfer._require_isolated_job"), patch("resource.setrlimit"), patch("scribeflow.cloud_transfer._install_cli") as install, patch("scribeflow.cloud_transfer.check_source_capacity") as capacity:
            transfer = CloudWorkspaceTransfer(self.credential, self.file_id, self.private)
            def fake_install(path):
                path.touch(mode=0o500)
            install.side_effect = fake_install
            def fake_run(argv, **kwargs):
                self.assertEqual(argv[1], "--oauth_token=" + self.credential.access_token)
                self.assertFalse(kwargs["shell"])
                self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
                self.assertNotIn("SCRIBEFLOW_DRIVE_JOB_KEY", kwargs["env"])
                self.assertEqual(kwargs["env"]["GWSCLI_TELEMETRY_ENABLED"], "0")
                if argv[3] == "get_file_metadata":
                    import json
                    return SimpleNamespace(returncode=0, stdout=json.dumps(self.root if argv[4] == "--fileId=root" else self.record).encode())
                self.assertEqual(argv[3:5], ["download_file_content", "--fileId=" + self.file_id])
                Path(argv[5].split("=", 1)[1]).write_bytes(self.data)
                return SimpleNamespace(returncode=0, stdout=None)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-other-secret", "SCRIBEFLOW_DRIVE_JOB_KEY": "synthetic-other-key"}), patch("subprocess.run", side_effect=fake_run) as run:
                dest = self.private / "audio"
                self.assertEqual(transfer.download(self.drive, self.record, dest), hashlib.sha256(self.data).hexdigest())
                self.assertEqual(dest.read_bytes(), self.data)
                self.assertEqual(run.call_count, 3)
                self.assertFalse(list(self.private.glob(".transfer-*")))
                for args in (("drive", "trash_file", "--fileId=" + self.file_id),
                             ("drive", "get_file_metadata", "--fileId=other", "--excludeContentSnippets"),
                             ("drive", "download_file_content", "--fileId=" + self.file_id, "--destinationPath=/outside")):
                    with self.assertRaises(DriveTransferError):
                        transfer._run(*args)
                self.assertEqual(run.call_count, 3)
                self.credential.expires_at = 0
                with self.assertRaises(DriveTransferError):
                    transfer._run("drive", "get_file_metadata", "--fileId=root", "--excludeContentSnippets")
                self.assertEqual(run.call_count, 3)
            install.assert_called_once()
            capacity.assert_called_once_with(self.private, len(self.data))

    def test_invalid_binding_and_oversized_file_never_install_or_invoke_cli(self):
        with patch("scribeflow.cloud_transfer._require_isolated_job"), patch("scribeflow.cloud_transfer._install_cli") as install, patch("scribeflow.cloud_transfer.check_source_capacity", side_effect=DriveTransferError("Insufficient disk space")) as capacity:
            transfer = CloudWorkspaceTransfer(self.credential, self.file_id, self.private)
            for drive, record in ((Mock(credential=object()), self.record),
                                  (self.drive, {**self.record, "id": "another-file"}),
                                  (self.drive, {**self.record, "fileSize": str(8 * 1024**3)})):
                with self.assertRaises(DriveTransferError):
                    transfer.download(drive, record, self.private / "audio")
            install.assert_not_called()
            capacity.assert_called_once_with(self.private, 8 * 1024**3)

    def test_cli_timeout_is_content_free(self):
        with patch("scribeflow.cloud_transfer._require_isolated_job"):
            transfer = CloudWorkspaceTransfer(self.credential, self.file_id, self.private)
            transfer.executable.touch(mode=0o500)
            with patch("subprocess.run", side_effect=subprocess.TimeoutExpired([self.credential.access_token], 45)):
                with self.assertRaises(DriveTransferError) as failure:
                    transfer._run("drive", "get_file_metadata", "--fileId=root", "--excludeContentSnippets")
            self.assertNotIn(self.credential.access_token, str(failure.exception))
