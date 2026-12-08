"""Native-profile transfer and cross-execution claim tests."""

import hashlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from contextlib import nullcontext

from scribeflow.cloud_transfer import (CLI_URL, CloudWorkspaceTransfer,
    _install_cli, _require_isolated_job, remote_transfer_enabled, configured_native_profiles, _profile_claim,
    _completed_execution, PROFILE_CLAIM)
from scribeflow.drive_transfer import DriveTransferError


class CloudTransferTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.private = Path(root.name).resolve() / "scratch"
        self.private.mkdir()
        self.profile = self.private.parent / "native-profile"
        self.profile.mkdir()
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
        with patch("scribeflow.cloud_transfer._require_isolated_job"), patch("scribeflow.cloud_transfer._lock_native_profile", return_value=nullcontext()) as lock, patch("resource.setrlimit"), patch("scribeflow.cloud_transfer._install_cli") as install, patch("scribeflow.cloud_transfer.check_source_capacity") as capacity:
            transfer = CloudWorkspaceTransfer(self.credential, self.file_id, self.private, self.profile)
            def fake_install(path):
                path.touch(mode=0o500)
            install.side_effect = fake_install
            def fake_run(argv, **kwargs):
                self.assertEqual(argv[1], "drive")
                self.assertFalse(any(self.credential.access_token in arg for arg in argv))
                self.assertEqual(kwargs["env"]["HOME"], str(self.profile))
                self.assertEqual(kwargs["env"]["XDG_CONFIG_HOME"], str(self.profile / ".config"))
                self.assertFalse(kwargs["shell"])
                self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
                self.assertNotIn("SCRIBEFLOW_DRIVE_JOB_KEY", kwargs["env"])
                self.assertEqual(kwargs["env"]["GWSCLI_TELEMETRY_ENABLED"], "0")
                if argv[2] == "get_file_metadata":
                    import json
                    return SimpleNamespace(returncode=0, stdout=json.dumps(self.root if argv[3] == "--fileId=root" else self.record).encode())
                self.assertEqual(argv[2:4], ["download_file_content", "--fileId=" + self.file_id])
                Path(argv[4].split("=", 1)[1]).write_bytes(self.data)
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
                # MCP authorization remains independent of the CLI login.
                self.credential.expires_at = 0
                self.assertEqual(transfer._metadata("root"), self.root)
                self.assertEqual(run.call_count, 4)
            install.assert_called_once()
            lock.assert_called_once()
            capacity.assert_called_once_with(self.private, len(self.data))

    def test_invalid_binding_and_oversized_file_never_install_or_invoke_cli(self):
        with patch("scribeflow.cloud_transfer._require_isolated_job"), patch("scribeflow.cloud_transfer._install_cli") as install, patch("scribeflow.cloud_transfer.check_source_capacity", side_effect=DriveTransferError("Insufficient disk space")) as capacity:
            transfer = CloudWorkspaceTransfer(self.credential, self.file_id, self.private, self.profile)
            for drive, record in ((Mock(credential=object()), self.record),
                                  (self.drive, {**self.record, "id": "another-file"}),
                                  (self.drive, {**self.record, "fileSize": str(8 * 1024**3)})):
                with self.assertRaises(DriveTransferError):
                    transfer.download(drive, record, self.private / "audio")
            install.assert_not_called()
            capacity.assert_called_once_with(self.private, 8 * 1024**3)

    def test_cli_timeout_is_content_free(self):
        with patch("scribeflow.cloud_transfer._require_isolated_job"):
            transfer = CloudWorkspaceTransfer(self.credential, self.file_id, self.private, self.profile)
            transfer.executable.touch(mode=0o500)
            with patch("subprocess.run", side_effect=subprocess.TimeoutExpired([self.credential.access_token], 45)):
                with self.assertRaises(DriveTransferError) as failure:
                    transfer._run("drive", "get_file_metadata", "--fileId=root", "--excludeContentSnippets")
            self.assertNotIn(self.credential.access_token, str(failure.exception))


    def test_missing_or_job_local_profile_is_rejected(self):
        with patch("scribeflow.cloud_transfer._require_isolated_job"):
            for value in ("", "relative", str(self.private), str(self.private / "missing")):
                with self.subTest(value=value):
                    with self.assertRaises(DriveTransferError):
                        CloudWorkspaceTransfer(self.credential, self.file_id, self.private, Path(value))

    def test_enrolled_profiles_are_distinct_and_cannot_escape_the_mount(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(configured_native_profiles(), {})
        env = {"SCRIBEFLOW_REMOTE_TRANSFER": "official-cli"}
        entries = {"owner-a": "native-profile", "owner-b": "other-profile"}
        with patch.dict(os.environ, {**env, "SCRIBEFLOW_GWSCLI_PROFILES": json.dumps(entries)}, clear=True):
            self.assertEqual(configured_native_profiles(), {
                "owner-a": Path("/profile/native-profile"), "owner-b": Path("/profile/other-profile")})
            self.assertIsNone(configured_native_profiles().get("owner-c"))
        for bad in ("", "{}", "[]", '{"a":"../other"}', '{"a":"/outside"}',
                    '{"a":"same","b":"same"}', '{"bad/subject":"native-profile"}'):
            with self.subTest(bad=bad), patch.dict(os.environ, {**env, "SCRIBEFLOW_GWSCLI_PROFILES": bad}, clear=True):
                with self.assertRaises(ValueError):
                    configured_native_profiles()


class ProfileClaimTests(unittest.TestCase):
    old = "projects/test-project/locations/us-central1/jobs/worker/executions/worker-old"
    new = "projects/test-project/locations/us-central1/jobs/worker/executions/worker-new"

    def setUp(self):
        self.claims = Mock()
        self.session = Mock()
        self.claim = {"updateTime": "new"}
        self.previous = {"updateTime": "old", "fields": {"owner": {"stringValue": self.old}}}

    def lock(self):
        return _profile_claim(self.claims, self.session, self.new, "test-project")

    def test_atomic_acquisition_and_exact_version_release_even_after_failure(self):
        self.claims.create.return_value = self.claim
        with self.assertRaisesRegex(ValueError, "transfer"):
            with self.lock():
                raise ValueError("transfer")
        self.claims.delete.assert_called_once_with(PROFILE_CLAIM, self.claim)
        self.session.request.assert_not_called()

    def test_busy_and_unknown_execution_never_reclaimed(self):
        self.claims.create.return_value = None
        self.claims.read.return_value = self.previous
        for status, payload in ((200, {"name": self.old}), (403, {}), (404, {}),
                                (200, {"name": self.new, "completionTime": "done"})):
            with self.subTest(status=status, payload=payload):
                self.session.request.return_value = Mock(status_code=status, json=Mock(return_value=payload))
                with self.assertRaisesRegex(DriveTransferError, "busy"):
                    with self.lock():
                        self.fail("Busy profile acquired")
        self.claims.reset.assert_not_called()
        self.claims.delete.assert_not_called()

    def test_only_terminal_execution_can_be_reclaimed_using_cas(self):
        self.claims.create.return_value = None
        self.claims.read.return_value = self.previous
        self.session.request.return_value = Mock(status_code=200, json=Mock(return_value={"name": self.old, "completionTime": "done"}))
        self.claims.reset.return_value = self.claim
        with self.lock():
            pass
        self.assertEqual(self.claims.reset.call_args.args[:2], (PROFILE_CLAIM, self.previous))
        self.claims.delete.assert_called_once_with(PROFILE_CLAIM, self.claim)
        self.claims.reset.return_value = None
        with self.assertRaisesRegex(DriveTransferError, "busy"):
            with self.lock():
                self.fail("Lost CAS race")
        self.claims.delete.assert_called_once()

    def test_invalid_holder_never_calls_run_api(self):
        for holder in ("", "https://example.test", self.old.replace("test-project", "other-project")):
            self.assertFalse(_completed_execution(self.session, holder, "test-project"))
        self.session.request.assert_not_called()
