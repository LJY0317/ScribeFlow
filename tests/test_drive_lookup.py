"""Local OAuth and metadata-only inventory through the same official MCP backend."""

import unittest
import tempfile
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scribeflow.drive_lookup import folder_id, scan_drive, LocalDriveCredential
from scribeflow.drive_mcp import DriveMCPError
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

    def test_explicit_verification_is_bounded_and_respects_edited_transcripts(self):
        blob = b"synthetic audio"
        sha = hashlib.sha256(blob).hexdigest()
        metadata = TranscriptMetadata("recording.m4a", len(blob), 10, "OpenAI", "whisper-1", datetime.now(timezone.utc))
        text = stamp_transcript("speech", sha, metadata).encode()
        records = [
            {"id": "a", "title": "a.m4a", "parentId": "folder", "fileSize": str(len(blob)), "etag": "a1"},
            {"id": "b", "title": "a.txt", "parentId": "folder", "fileSize": str(len(text)), "etag": "b1", "mimeType": "text/plain"},
            {"id": "c", "title": "c.m4a", "parentId": "folder", "fileSize": str(len(blob)), "etag": "c1"},
            {"id": "d", "title": "c.txt", "parentId": "folder", "fileSize": str(len(text)), "etag": "d1", "mimeType": "text/plain"},
        ]
        for edited, mismatch in ((False, False), (True, False), (False, True)):
            with self.subTest(edited=edited, mismatch=mismatch), tempfile.TemporaryDirectory() as folder, \
                 patch("scribeflow.pipeline.cache_root", return_value=Path(folder)), \
                 patch("scribeflow.drive_lookup.local_drive") as local:
                drive = local.return_value
                drive.search.return_value = records
                drive.metadata.side_effect = lambda identifier: next(dict(r) for r in records if r["id"] == identifier)
                def download(record, destination):
                    self.assertEqual(record["id"], "a")
                    destination.write_bytes(blob)
                    return "f" * 64 if mismatch else sha
                drive.download_to.side_effect = download
                drive.read_blob.return_value = text.replace(b"speech", b"edited") if edited else text
                result = scan_drive("root", limit=1, include_models=True, verify_existing=True)
                self.assertEqual(result["verified_audio_count"], 1)
                self.assertEqual(result["already_transcribed"], 0 if mismatch else 1)
                self.assertEqual(result["unverified_count"], 2 if mismatch else 1)
                self.assertEqual(result["transcribed"][0]["upgrade_candidate"], not (edited or mismatch))
                self.assertEqual(result["transcribed"][0]["status"], "source_mismatch" if mismatch else "skipped_existing")
                drive.download_to.assert_called_once()
                drive.read_blob.assert_called_once()
                self.assertFalse(drive.download_to.call_args.args[1].exists())

    def test_verification_rejects_changed_audio_before_claiming_a_match(self):
        records = [{"id": "a", "title": "a.m4a", "parentId": "folder", "fileSize": "5", "etag": "v1"},
                   {"id": "b", "title": "a.txt", "parentId": "folder", "fileSize": "20", "mimeType": "text/plain"}]
        with tempfile.TemporaryDirectory() as folder, \
             patch("scribeflow.pipeline.cache_root", return_value=Path(folder)), \
             patch("scribeflow.drive_lookup.local_drive") as local:
            drive = local.return_value
            drive.search.return_value = records
            drive.metadata.side_effect = [records[0], {**records[0], "etag": "v2"}]
            drive.download_to.return_value = "a" * 64
            with self.assertRaisesRegex(DriveMCPError, "changed"):
                scan_drive("root", limit=1, verify_existing=True)
            drive.read_blob.assert_not_called()
            self.assertFalse(drive.download_to.call_args.args[1].parent.exists())
