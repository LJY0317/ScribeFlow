"""Local OAuth and metadata-only inventory through the same official MCP backend."""

import unittest
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scribeflow.drive_lookup import folder_id, scan_drive, LocalDriveCredential
from scribeflow.provenance import TranscriptMetadata, stamp_transcript


class DriveLookupTests(unittest.TestCase):
    def test_folder_id_and_shared_url(self):
        identifier = "folder_123456789012345"
        self.assertEqual(folder_id(identifier), identifier)
        self.assertEqual(folder_id("root"), "root")
        self.assertEqual(folder_id(f"https://drive.google.com/drive/u/0/folders/{identifier}"), identifier)
        with self.assertRaises(ValueError):
            folder_id("gdrive:foo")

    def test_scan_never_downloads_audio_just_to_verify_existing_pairs(self):
        records = [
            {"id": "a", "title": "recording.m4a", "parentId": "folder", "fileSize": "1024"},
            {"id": "b", "title": "recording.txt", "mimeType": "text/plain", "parentId": "folder", "fileSize": "100"},
            {"id": "c", "title": "lecture.m4a", "parentId": "folder", "fileSize": "2048"},
            {"id": "d", "title": "notes.pdf", "parentId": "folder", "fileSize": "512"},
            {"id": "e", "title": "unsupported.opus", "parentId": "folder", "fileSize": "512"},
            {"id": "f", "title": "recording.m4a", "parentId": "other", "fileSize": "512"},
        ]
        with patch("scribeflow.drive_lookup.local_drive") as local:
            local.return_value.search.return_value = records
            result = scan_drive("root", recursive=True)
            local.return_value.search.assert_called_once_with("trashed = false and 'root' in ancestors")
            local.return_value.read_blob.assert_not_called()
            local.return_value.download_to.assert_not_called()
        self.assertEqual(result["total_audio"], 3)
        self.assertEqual(result["already_transcribed"], 0)
        self.assertEqual(result["unverified_count"], 1)
        self.assertEqual(result["untranscribed_count"], 2)
        self.assertEqual(result["untranscribed"][0]["drive_file_id"], "c")

    def test_model_inventory_only_reads_selected_text_and_never_marks_unverified_as_upgrade(self):
        sha = "a" * 64
        metadata = TranscriptMetadata("recording.m4a", 5, 10, "OpenAI", "whisper-1", datetime.now(timezone.utc))
        records = [
            {"id": "a", "title": "recording.m4a", "parentId": "folder", "fileSize": "5"},
            {"id": "b", "title": "recording.txt", "mimeType": "text/plain", "parentId": "folder", "fileSize": "102"},
            {"id": "c", "title": "recording.md", "mimeType": "text/markdown", "parentId": "folder", "fileSize": "102"},
        ]
        with patch("scribeflow.drive_lookup.local_drive") as local:
            local.return_value.search.return_value = records
            local.return_value.read_blob.return_value = stamp_transcript("speech", sha, metadata).encode()
            result = scan_drive("root", include_models=True, limit=1)
            local.return_value.read_blob.assert_called_once_with(records[1])
            local.return_value.download_to.assert_not_called()
        entry = result["transcribed"][0]
        self.assertEqual(entry["recorded_source_sha256"], sha)
        self.assertEqual(entry["model"]["model_id"], "whisper-1")
        self.assertFalse(entry["upgrade_candidate"])
        self.assertTrue(result["model_inventory_limited"])

    def test_local_auth_requires_private_dedicated_credentials(self):
        with tempfile.TemporaryDirectory() as directory, patch("pathlib.Path.home", return_value=Path(directory)), patch.dict("os.environ", {"SCRIBEFLOW_DRIVE_CREDENTIALS": ""}):
            with self.assertRaisesRegex(ValueError, "SCRIBEFLOW_DRIVE_CREDENTIALS"):
                LocalDriveCredential()
