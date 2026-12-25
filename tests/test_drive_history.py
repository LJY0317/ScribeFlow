"""History uses only current Google access and actual transcript footers."""

import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from scribeflow.drive_history import list_transcriptions, find_moved_matches
from scribeflow.drive_mcp import DriveMCPError, DriveApprovalRequired
from scribeflow.provenance import TranscriptMetadata, stamp_transcript


class DriveHistoryTests(unittest.TestCase):
    sha = "a" * 64
    source_id = "source_" + "b" * 25

    def setUp(self):
        self.drive = Mock()
        self.record = {"id": "text_" + "c" * 25, "title": "renamed.md", "mimeType": "text/markdown",
                       "owner": "owner@example.com"}
        self.text = stamp_transcript("speech", self.sha, TranscriptMetadata(
            "original.m4a", 123, 2, "OpenAI", "gpt-transcribe", datetime.now(timezone.utc),
            run={"schema": 1, "source_drive_file_id": self.source_id, "prompt": "private hint"})).encode()
        self.drive.read_blob.return_value = self.text
        self.drive.search_page.return_value = {"files": [self.record], "nextPageToken": "next"}

    def test_folderless_transcript_and_source_id_are_visible_without_body_or_hint(self):
        result = list_transcriptions(self.drive)
        row = result["transcriptions"][0]
        self.assertEqual(row["source_drive_file_id"], self.source_id)
        self.assertEqual(row["source_sha256"], self.sha)
        self.assertIsNone(row["parent_id"])
        self.assertEqual(row["owner"], "owner@example.com")
        self.assertIsNone(row["shared_with_me"])
        self.assertIsNone(row["shared_with_me_time"])
        self.assertNotIn("private hint", str(result))
        self.assertNotIn("speech", str(result))
        self.assertEqual(result["next_page_token"], "next")
        self.assertFalse(result["absence_proven"])
        self.assertIn("fullText contains 'ScribeFlow'", self.drive.search_page.call_args.args[0])
        self.assertEqual(self.drive.search_page.call_args.kwargs["page_size"], 20)

    def test_upgrade_candidate_uses_footer_and_body_without_reading_audio(self):
        old = stamp_transcript("speech", self.sha, TranscriptMetadata(
            "original.m4a", 123, 2, "OpenAI", "whisper-1", datetime.now(timezone.utc)))
        self.drive.read_blob.return_value = old.encode()
        result = list_transcriptions(self.drive)
        self.assertFalse(result["source_audio_verified"])
        self.assertEqual(result["transcriptions"][0]["upgrade_candidate_model"], "gpt-transcribe")
        self.assertEqual(result["transcriptions"][0]["output_format"], "md")
        self.drive.read_blob.return_value = old.replace("speech", "edited", 1).encode()
        self.assertIsNone(list_transcriptions(self.drive)["transcriptions"][0]["upgrade_candidate_model"])
        self.drive.download_to.assert_not_called()

    def test_google_sharing_time_is_not_confused_with_outbound_sharing(self):
        timestamp = "2026-12-08T01:00:00Z"
        self.drive.search_page.return_value = {"files": [dict(self.record, sharedWithMeTime=timestamp),
            dict(self.record, id="shared_drive_text", sharedDriveId="shared_drive_id")]}
        rows = list_transcriptions(self.drive)["transcriptions"]
        self.assertTrue(rows[0]["shared_with_me"])
        self.assertEqual(rows[0]["shared_with_me_time"], timestamp)
        self.assertIsNone(rows[1]["shared_with_me"])
        self.assertEqual(rows[1]["shared_drive_id"], "shared_drive_id")

    def test_legacy_sha_filter_and_full_scan_do_not_require_index(self):
        self.drive.read_blob.return_value = stamp_transcript("legacy", self.sha).encode()
        result = list_transcriptions(self.drive, source_sha256=self.sha, scope="owned", scan_all=True,
                                     page_token="current")
        self.assertEqual(len(result["transcriptions"]), 1)
        self.assertIsNone(result["transcriptions"][0]["source_drive_file_id"])
        query, token = self.drive.search_page.call_args.args
        self.assertNotIn("fullText", query)
        self.assertIn("owner = 'me'", query)
        self.assertEqual(token, "current")
        self.assertEqual(list_transcriptions(self.drive, source_file_id=self.source_id)["transcriptions"], [])

    def test_trash_non_footer_and_unreadable_are_not_confirmed_transcripts(self):
        self.drive.search_page.return_value = {"files": [dict(self.record, trashed=True),
            dict(self.record, id="other"), dict(self.record, id="unreadable")], "incompleteSearch": True}
        self.drive.read_blob.side_effect = [b"ScribeFlow mentioned in an ordinary document", DriveMCPError("unavailable")]
        result = list_transcriptions(self.drive)
        self.assertEqual(result["transcriptions"], [])
        self.assertEqual(result["unreadable_candidates"], 1)
        self.assertTrue(result["incomplete_search"])
        self.assertEqual(result["page_verification"], "incomplete")
        self.assertEqual(result["read_failure_reasons"], {"drive_error": 1})
        self.assertEqual(self.drive.read_blob.call_count, 2)

    def test_failed_reads_are_not_a_verified_empty_page_or_raw_error_disclosure(self):
        self.drive.search_page.return_value = {"files": [self.record, dict(self.record, id="second")]}
        self.drive.read_blob.side_effect = [DriveMCPError("private upstream payload", reason="provider_tool_error"),
                                            DriveMCPError("private data", reason="untrusted arbitrary message")]
        result = list_transcriptions(self.drive)
        self.assertEqual(result["transcriptions"], [])
        self.assertEqual(result["unreadable_candidates"], 2)
        self.assertEqual(result["page_verification"], "incomplete")
        self.assertFalse(result["absence_proven"])
        self.assertEqual(result["read_failure_reasons"], {"provider_tool_error": 1, "drive_error": 1})
        self.assertNotIn("private", str(result))
        self.assertNotIn("untrusted arbitrary message", str(result))
        self.assertEqual(self.drive.read_blob.call_count, 2)

    def test_hyphenated_source_id_is_searched_in_parts_but_matched_exactly(self):
        source_id = "1AB_cd-EF23gh-IJ45kl"
        self.drive.read_blob.return_value = self.text.replace(self.source_id.encode(), source_id.encode())
        found = list_transcriptions(self.drive, source_file_id=source_id)["transcriptions"]
        self.assertEqual([row["source_drive_file_id"] for row in found], [source_id])
        self.assertIn("fullText contains '1AB_cd EF23gh IJ45kl'", self.drive.search_page.call_args.args[0])
        self.assertEqual(list_transcriptions(self.drive, source_file_id="1AB_cd-IJ45kl-EF23gh")["transcriptions"], [])

    def test_read_approval_is_not_silently_bypassed(self):
        self.drive.read_blob.side_effect = DriveApprovalRequired("approval required")
        with self.assertRaises(DriveApprovalRequired):
            list_transcriptions(self.drive)

    def test_search_hit_needs_exact_footer_and_move_is_not_restricted_to_parent(self):
        self.drive.search.return_value = [self.record, dict(self.record, id="wrong")]
        self.drive.read_blob.side_effect = [self.text, stamp_transcript("other", "d" * 64).encode()]
        self.assertEqual(find_moved_matches(self.drive, ("original.txt",), self.sha), [(self.record, self.text)])
        query = self.drive.search.call_args.args[0]
        self.assertIn("title = 'original.txt'", query)
        self.assertIn("fullText contains '" + self.sha + "'", query)
        self.assertNotIn("parentId", query)
