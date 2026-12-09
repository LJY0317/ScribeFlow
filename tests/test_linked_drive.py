import json
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from contextlib import nullcontext
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

from scribeflow.cloud_worker import run_job
from scribeflow.linked_drive import DRIVE_SCOPE, DriveCredential, search_files


FILE_ID = "audio_" + "a" * 26
FOLDER_ID = "folder_" + "b" * 20
DRIVE_ID = "drive_" + "c" * 20


class LinkedDriveTests(unittest.TestCase):
    def test_search_uses_each_connections_bearer_and_google_pagination(self):
        for token, drive_id in (("google-a", ""), ("google-b", DRIVE_ID)):
            auth = SimpleNamespace(scopes=[DRIVE_SCOPE], token=token, expires_at=time.time() + 3600)
            credential = DriveCredential.from_connection(auth)
            with patch("scribeflow.linked_drive.DriveMCP") as client:
                client.return_value.search_page.return_value = {"files": [], "nextPageToken": "more"}
                result = search_files(credential, "Owner's", "current", drive_id)
            query = "trashed = false and title contains 'Owner\\'s'"
            if drive_id:
                query += f" and '{drive_id}' in ancestors"
            client.assert_called_once_with(credential)
            client.return_value.search_page.assert_called_once_with(query, "current")
            self.assertEqual(result["nextPageToken"], "more")

    def test_metadata_check_does_not_claim_download_was_verified(self):
        from scribeflow.linked_drive import check_file
        credential = DriveCredential("test", int(time.time()) + 3600)
        with patch("scribeflow.linked_drive.DriveMCP") as client:
            client.return_value.metadata.side_effect = [
                {"id": FILE_ID, "title": "recording.m4a", "parentId": FOLDER_ID, "fileSize": "1024"},
                {"id": FOLDER_ID, "mimeType": "application/vnd.google-apps.folder",
                 "capabilities": {"canAddChildren": True}},
            ]
            result = check_file(credential, FILE_ID)
        self.assertTrue(result["can_download"])
        self.assertFalse(result["download_verified"])
        self.assertTrue(result["can_save_transcript"])
        client.return_value.download_to.assert_not_called()

    def test_metadata_preflight_reports_direct_mcp_size_limit(self):
        from scribeflow.drive_mcp import MAX_DIRECT_MCP_BYTES
        from scribeflow.linked_drive import check_file
        credential = DriveCredential("test", int(time.time()) + 3600)
        with patch("scribeflow.linked_drive.DriveMCP") as client:
            client.return_value.metadata.return_value = {
                "id": FILE_ID, "title": "recording.m4a", "fileSize": str(MAX_DIRECT_MCP_BYTES + 1),
            }
            result = check_file(credential, FILE_ID)
        self.assertFalse(result["can_download"])
        self.assertEqual(result["download_blocker"], "mcp_size_limit")
        client.return_value.download_to.assert_not_called()

    def test_remote_cli_preflight_defers_capacity_check_to_worker(self):
        from scribeflow.linked_drive import check_file
        credential = DriveCredential("synthetic", int(time.time()) + 3600)
        with patch("scribeflow.linked_drive.DriveMCP") as client:
            for size, permitted in ((68_470_744, True), (768 * 1024**2, True),
                                    (10 * 1024**3, True), (0, False)):
                client.return_value.metadata.return_value = {"id": FILE_ID, "title": "sample.m4a", "fileSize": str(size)}
                result = check_file(credential, FILE_ID, max_audio_bytes=None)
                self.assertEqual(result["can_download"], permitted)
                self.assertFalse(result["download_verified"])
                self.assertTrue(result["capacity_check_required"])
                self.assertIsNone(result["download_blocker"])
            client.return_value.download_to.assert_not_called()

    def test_worker_uses_only_the_job_accounts_token_and_private_directory(self):
        key = Fernet.generate_key().decode()
        with patch.dict(os.environ, {
            "OPENAI_API_KEY": "test",
            "SCRIBEFLOW_DRIVE_JOB_KEY": key,
            "SCRIBEFLOW_SOURCE_FILE_ID": FILE_ID,
        }, clear=True):
            credential = DriveCredential("google-b", int(time.time()) + 3600, "sf-oauth-v2-" + "a" * 64 + "__" + "b" * 43, "google-b")
            os.environ["SCRIBEFLOW_REQUEST_OWNER"] = "google-b"
            os.environ["SCRIBEFLOW_LINKED_DRIVE_ENVELOPE"] = envelope = credential.seal(FILE_ID)
            self.assertNotIn("google-b", envelope)
            with self.assertRaises(PermissionError):
                DriveCredential.open(envelope, "another_" + "b" * 26)

            def inspect_config(credential, file_id, private, **kwargs):
                self.assertEqual(credential.access_token, "google-b")
                self.assertEqual(Path(os.environ["SCRIBEFLOW_CACHE_DIR"]).parent, private)
                self.assertNotIn("RCLONE_CONFIG", os.environ)
                self.assertFalse((private / "rclone.conf").exists())
                self.assertEqual(file_id, FILE_ID)
                return {"ok": True, "private": private}

            with patch("scribeflow.cloud_worker._job_authorization", return_value=nullcontext(Mock())), patch("scribeflow.cloud_worker.transcribe_drive", side_effect=inspect_config):
                result = run_job()
            self.assertTrue(result["ok"])
            self.assertFalse(result["private"].exists())
