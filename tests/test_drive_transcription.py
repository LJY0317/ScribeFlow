"""Linked-account Drive ID workflow, with no real API or user data."""

import hashlib
import tempfile
import unittest
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from scribeflow.drive_mcp import DriveMCPError, DriveApprovalRequired

from scribeflow.drive_transcription import transcribe_drive, trash_transcripts, DriveTranscriptionError
from scribeflow.linked_drive import DriveCredential
from scribeflow.provenance import TranscriptMetadata, stamp_transcript, transcript_model


class DriveTranscriptionTests(unittest.TestCase):
    def setUp(self):
        self.private = tempfile.TemporaryDirectory()
        self.addCleanup(self.private.cleanup)
        self.root = Path(self.private.name)
        self.audio_id = "audio_" + "a" * 25
        self.text_id = "text_" + "b" * 25
        self.folder = "folder_" + "c" * 25
        self.audio = b"synthetic recording"
        self.sha = hashlib.sha256(self.audio).hexdigest()
        self.credential = DriveCredential("test", 0)
        self.source = {"id": self.audio_id, "title": "sample.m4a", "parentId": self.folder,
                       "mimeType": "audio/mp4", "fileSize": str(len(self.audio)), "etag": "source-v1"}
        self.old_text = stamp_transcript("Old speech", self.sha).encode()
        self.metadata = TranscriptMetadata("sample.m4a", len(self.audio), 1, "OpenAI",
                                           "gpt-transcribe", datetime.now(timezone.utc))
        self.new_text = stamp_transcript("New speech", self.sha, self.metadata).encode()
        self.target = {"id": self.text_id, "title": "sample.txt", "mimeType": "text/plain",
                       "fileSize": str(len(self.old_text)), "etag": "text-v1", "parentId": self.folder,
                       "capabilities": {"canEdit": True}}
        self.parent = {"id": self.folder, "mimeType": "application/vnd.google-apps.folder",
                       "capabilities": {"canAddChildren": True}}
        adapter = patch("scribeflow.drive_transcription.DriveMCP")
        self.drive = adapter.start().return_value
        self.addCleanup(adapter.stop)
        self.file_metadata = self.drive.metadata
        self.file_metadata.side_effect = lambda file_id: dict({
            self.audio_id: self.source, self.text_id: self.target, self.folder: self.parent,
        }[file_id])
        self.download_file = self.drive.download_to
        self.download_file.side_effect = self.fake_download
        self.read_transcript = self.drive.read_blob
        self.read_transcript.return_value = self.old_text
        self.create_transcript = self.drive.create_text
        self.create_transcript.return_value = {"id": self.text_id}
        self.update_transcript = self.drive.replace_text
        self.update_transcript.return_value = {"id": self.text_id}
        self.find_transcripts_by_name = self.drive.search
        self.find_transcripts_by_name.return_value = []
        for name, kwargs in {
            "_siblings": {"return_value": []},
            "can_add_to_folder": {"return_value": True},
            "transcribe": {"side_effect": self.fake_engine},
        }.items():
            p = patch("scribeflow.drive_transcription." + name, **kwargs)
            setattr(self, "sibling_transcripts" if name == "_siblings" else name, p.start())
            self.addCleanup(p.stop)

    def fake_download(self, record, destination):
        self.assertEqual(record["id"], self.audio_id)
        destination.write_bytes(self.audio)
        return self.sha

    def fake_engine(self, source, output_format, **kwargs):
        self.assertEqual(Path(source).read_bytes(), self.audio)
        self.assertEqual(kwargs["source_filename"], "sample.m4a")
        self.assertEqual(kwargs["source_drive_file_id"], self.audio_id)
        self.assertFalse(kwargs["retain_chunks"])
        output = Path(source).with_suffix("." + output_format)
        output.write_bytes(self.new_text)
        return {"ok": True, "transcript": str(output), "model": "gpt-transcribe"}

    def run_drive(self, **kwargs):
        return transcribe_drive(self.credential, self.audio_id, self.root, **kwargs)

    def test_reuse_only_never_infers_or_writes_when_missing_or_upgrade_available(self):
        from unittest.mock import Mock
        marker, publish = Mock(), Mock()
        self.assertEqual(self.run_drive(reuse_only=True, before_inference=marker,
                                        publish_callback=publish)["status"], "reuse_not_found")
        self.existing_model("whisper-1", name="sample.md")
        result = self.run_drive(reuse_only=True, before_inference=marker, publish_callback=publish)
        self.assertEqual(result["status"], "skipped_existing")
        self.assertEqual(result["transcript_file_id"], self.text_id)
        self.assertEqual(result["output_format"], "md")
        self.assertEqual(result["model"], "whisper-1")
        self.assertEqual(result["requested_model"], "gpt-transcribe")
        self.assertEqual(result["upgrade_candidate_model"], "gpt-transcribe")
        self.transcribe.assert_not_called()
        self.update_transcript.assert_not_called()
        self.create_transcript.assert_not_called()
        marker.assert_not_called()
        publish.assert_not_called()
        with self.assertRaises(ValueError):
            self.run_drive(reuse_only=True, replace_existing=True)

    def test_revoked_before_inference_never_submits_or_publishes(self):
        from unittest.mock import Mock
        from scribeflow.cloud_grant import ConnectionRevoked
        guard = Mock(side_effect=ConnectionRevoked("revoked"))
        before = Mock()
        with self.assertRaises(ConnectionRevoked):
            self.run_drive(authorization_check=guard, before_inference=before)
        self.transcribe.assert_not_called()
        before.assert_not_called()
        self.create_transcript.assert_not_called()

    def test_revoked_after_inference_does_not_store_or_publish_draft(self):
        from unittest.mock import Mock
        from scribeflow.cloud_grant import ConnectionRevoked
        guard = Mock(side_effect=[None, ConnectionRevoked("revoked")])
        publish = Mock()
        with self.assertRaises(ConnectionRevoked):
            self.run_drive(authorization_check=guard, publish_callback=publish)
        self.transcribe.assert_called_once()
        self.assertIs(self.transcribe.call_args.kwargs["before_request"], guard)
        publish.assert_not_called()
        self.create_transcript.assert_not_called()

    def test_new_markdown_is_uploaded_by_parent_id_with_actual_returned_id(self):
        result = self.run_drive(output_format="md")
        self.download_file.assert_called_once_with(self.source, self.root / "audio.m4a")
        self.create_transcript.assert_called_once_with(self.folder, "sample.md", self.new_text, "text/markdown")
        self.assertEqual(result["transcript_file_id"], self.text_id)
        self.assertEqual(result["output_format"], "md")

    def test_gemini_has_separate_sibling_and_keeps_existing_openai(self):
        gemini = "gemini-3.5-transcribe"
        self.new_text = stamp_transcript("Gemini speech", self.sha,
            replace(self.metadata, provider="Google", model_id=gemini)).encode()
        self.transcribe.side_effect = lambda source, **kwargs: {
            **self.fake_engine(source, **kwargs), "model": gemini,
        }
        result = self.run_drive(model=gemini)
        self.assertEqual(result["model"], gemini)
        self.assertEqual(self.transcribe.call_args.kwargs["model"], gemini)
        self.create_transcript.assert_called_once_with(
            self.folder, "sample (gemini-3.5-transcribe).txt", self.new_text, "text/plain")
        self.update_transcript.assert_not_called()
        self.assertIn("sample (gemini-3.5-transcribe).txt", self.sibling_transcripts.call_args_list[0].args[2])
        self.assertNotIn("sample.txt", self.sibling_transcripts.call_args_list[0].args[2])
        # Verified alternative of the same model is reused.
        self.transcribe.reset_mock()
        self.create_transcript.reset_mock()
        self.sibling_transcripts.return_value = [dict(self.target, title="sample (gemini-3.5-transcribe).txt")]
        self.read_transcript.return_value = self.new_text
        result = self.run_drive(model=gemini)
        self.assertEqual(result["status"], "skipped_existing")
        self.assertEqual(result["model"], gemini)
        self.transcribe.assert_not_called()
        self.create_transcript.assert_not_called()

    def test_detail_variant_is_separate_and_reused_only_if_recorded(self):
        gemini = "gemini-3.5-transcribe"
        self.new_text = stamp_transcript("[speaker segment 1/spk_1] speech", self.sha,
            replace(self.metadata, provider="Google", model_id=gemini, detail="speakers")).encode()
        self.transcribe.side_effect = lambda source, **kwargs: {
            **self.fake_engine(source, **kwargs), "model": gemini,
        }
        name = "sample (gemini-3.5-transcribe, speakers).txt"
        self.assertEqual(self.run_drive(model=gemini, detail="speakers")["status"], "created")
        self.create_transcript.assert_called_once_with(self.folder, name, self.new_text, "text/plain")
        self.assertEqual(self.transcribe.call_args.kwargs["detail"], "speakers")
        self.update_transcript.assert_not_called()
        self.sibling_transcripts.return_value = [dict(self.target, title=name)]
        self.read_transcript.return_value = self.new_text
        self.transcribe.reset_mock()
        self.assertEqual(self.run_drive(model=gemini, detail="speakers")["status"], "skipped_existing")
        self.transcribe.assert_not_called()
        self.read_transcript.return_value = stamp_transcript("plain speech", self.sha,
            replace(self.metadata, provider="Google", model_id=gemini)).encode()
        with self.assertRaises(DriveTranscriptionError) as err:
            self.run_drive(model=gemini, detail="speakers")
        self.assertEqual(err.exception.code, "destination_conflict")
        self.transcribe.assert_not_called()

    def test_verified_other_format_is_reused_without_paid_work(self):
        self.sibling_transcripts.return_value = [self.target]
        result = self.run_drive(output_format="md")
        self.assertEqual(result["status"], "skipped_existing")
        self.assertEqual(result["output_format"], "txt")
        self.assertEqual(result["transcript_file_id"], self.text_id)
        self.download_file.assert_called_once()
        self.transcribe.assert_not_called()
        self.create_transcript.assert_not_called()

    def existing_model(self, model, *, edited=False, legacy=False, name="sample.txt"):
        contents = stamp_transcript("Old speech", self.sha, replace(self.metadata, model_id=model))
        if edited:
            contents = contents.replace("Old speech", "Human correction")
        if legacy:
            import re
            contents = re.sub(r" \| Transcript SHA256: [0-9a-f]{64}", "", contents)
        self.old_text = contents.encode()
        self.read_transcript.return_value = self.old_text
        self.target.update(title=name, fileSize=str(len(self.old_text)),
                           mimeType="text/markdown" if name.endswith(".md") else "text/plain", parentId=self.folder)
        self.sibling_transcripts.return_value = [self.target]

    def test_known_unchanged_model_is_upgraded_in_place_even_if_other_format_requested(self):
        self.existing_model("whisper-1", name="sample.md")
        result = self.run_drive()
        self.assertEqual(result["status"], "upgraded")
        self.assertEqual(result["previous_model"], "whisper-1")
        self.assertEqual(result["model"], "gpt-transcribe")
        self.assertEqual(result["output_format"], "md")
        self.assertEqual(result["transcript_file_id"], self.text_id)
        self.update_transcript.assert_called_once_with(self.target, self.new_text, "text/markdown")
        self.create_transcript.assert_not_called()

    def refusing(self, *providers):
        """Engine double: the named providers refuse, any other transcribes."""
        from scribeflow.models import ProviderRefused, model_spec
        self.used = []

        def engine(source, output_format, model="gpt-transcribe", **kwargs):
            self.used.append((model, kwargs.get("prompt")))
            provider = model_spec(model).provider
            if provider in providers:
                raise ProviderRefused(provider, "credits_exhausted")
            self.new_text = stamp_transcript("New speech", self.sha, replace(
                self.metadata, model_id=model, provider=provider)).encode()
            return {**self.fake_engine(source, output_format, **kwargs), "model": model}
        self.transcribe.side_effect = engine
        for adapter in ("openai_transcribe", "gemini_transcribe"):
            p = patch(f"scribeflow.{adapter}.is_configured", return_value=True)
            p.start()
            self.addCleanup(p.stop)

    def test_refused_default_provider_switches_and_keeps_the_ordinary_name(self):
        from unittest.mock import Mock
        self.refusing("OpenAI")
        begin, discard = Mock(), Mock()
        result = self.run_drive(prompt="context", before_inference=begin, inference_refused=discard)
        self.assertEqual(self.used, [("gpt-transcribe", "context"), ("gemini-3.5-transcribe", "")])
        self.assertEqual((result["model"], result["requested_model"]), ("gemini-3.5-transcribe", "gpt-transcribe"))
        self.assertEqual(result["provider_refusals"], [{"provider": "OpenAI", "reason": "credits_exhausted"}])
        self.assertIn("sample.txt", str(self.create_transcript.call_args))
        self.assertEqual((begin.call_count, discard.call_count), (2, 1))
        # Once the first provider works again, no second transcript is made.
        self.existing_model("gemini-3.5-transcribe")
        self.assertEqual(self.run_drive()["status"], "skipped_existing")
        self.assertEqual(len(self.used), 2)

    def test_refused_gemini_switches_to_the_ordinary_transcript_and_reuses_one(self):
        self.refusing("Google")
        result = self.run_drive(model="gemini-3.5-transcribe")
        self.assertEqual((result["model"], result["requested_model"]), ("gpt-transcribe", "gemini-3.5-transcribe"))
        self.assertIn("sample.txt", str(self.create_transcript.call_args))
        self.assertNotIn("gemini", str(self.create_transcript.call_args.args))

    def test_refused_gemini_reuses_an_existing_ordinary_transcript(self):
        self.refusing("Google")
        self.existing_model("gpt-transcribe")
        self.sibling_transcripts.side_effect = lambda drive, source, names: [self.target] if "sample.txt" in names else []
        result = self.run_drive(model="gemini-3.5-transcribe")
        self.assertEqual((result["status"], len(self.used)), ("skipped_existing", 1))
        self.assertEqual(result["provider_refusals"], [{"provider": "Google", "reason": "credits_exhausted"}])
        self.create_transcript.assert_not_called()

    def test_all_providers_refusing_or_unsupported_detail_reports_every_reason(self):
        from scribeflow.models import ProvidersUnavailable
        self.refusing("OpenAI", "Google")
        for options, providers in (({}, ["OpenAI", "Google"]), ({"model": "gemini-3.5-transcribe", "detail": "speakers"}, ["Google"])):
            with self.subTest(options=options), self.assertRaises(ProvidersUnavailable) as caught:
                self.run_drive(**options)
            self.assertEqual([item["provider"] for item in caught.exception.refusals], providers)
        self.create_transcript.assert_not_called()

    def test_ambiguous_provider_failure_never_switches(self):
        self.refusing()
        self.transcribe.side_effect = TimeoutError("may have been charged")
        with self.assertRaises(TimeoutError):
            self.run_drive()
        self.transcribe.assert_called_once()

    def test_legacy_body_requires_explicit_retranscription(self):
        self.existing_model("whisper-1", edited=True, legacy=True)
        self.assertEqual(self.run_drive()["status"], "skipped_existing")
        self.transcribe.assert_not_called()
        self.update_transcript.assert_not_called()
        self.assertEqual(self.run_drive(replace_existing=True)["status"], "replaced")
        self.update_transcript.assert_called_once()

    def test_same_unknown_diarized_or_edited_model_is_not_replaced(self):
        for model, edited in (("gpt-transcribe", False), ("unknown-model", False),
                              ("gpt-4o-transcribe-diarize", False), ("whisper-1", True)):
            with self.subTest(model=model, edited=edited):
                self.existing_model(model, edited=edited)
                self.assertEqual(self.run_drive()["status"], "skipped_existing")
        self.transcribe.assert_not_called()
        self.update_transcript.assert_not_called()

    def test_already_current_alternate_format_avoids_upgrading_older_requested_format(self):
        self.existing_model("whisper-1")
        alt = {**self.target, "title": "sample.md", "mimeType": "text/markdown", "id": "alt_" + "a" * 25}
        self.sibling_transcripts.return_value = [self.target, alt]
        self.read_transcript.side_effect = lambda record: (
            self.new_text if record["id"] == alt["id"] else self.old_text)
        result = self.run_drive()
        self.assertEqual(result["status"], "skipped_existing")
        self.assertEqual(result["transcript_file_id"], alt["id"])
        self.transcribe.assert_not_called()

    def test_uneditable_known_old_model_is_not_billed(self):
        self.existing_model("whisper-1")
        self.target["capabilities"]["canEdit"] = False
        self.assertEqual(self.run_drive()["status"], "skipped_existing")
        with self.assertRaises(PermissionError):
            self.run_drive(replace_existing=True)
        self.transcribe.assert_not_called()

    def test_moved_matching_transcript_is_found_for_explicit_replacement(self):
        self.find_transcripts_by_name.return_value = [self.target]
        self.assertEqual(self.run_drive(replace_existing=True)["status"], "replaced")
        self.update_transcript.assert_called_once()
        self.create_transcript.assert_not_called()

    def test_renamed_moved_same_model_is_reused_without_inference_or_edit(self):
        moved = dict(self.target, title="renamed.txt", parentId="different-folder", fileSize=str(len(self.new_text)))
        self.find_transcripts_by_name.return_value = [moved]
        self.read_transcript.return_value = self.new_text
        result = self.run_drive()
        self.assertEqual(result["status"], "skipped_existing")
        self.assertEqual(result["transcript_parent_id"], "different-folder")
        self.transcribe.assert_not_called()
        self.update_transcript.assert_not_called()
        self.create_transcript.assert_not_called()

    def test_google_doc_copy_is_reused_but_never_edited(self):
        copy = {**self.target, "id": "document_copy", "title": "sample", "mimeType": "application/vnd.google-apps.document"}
        self.sibling_transcripts.return_value = []
        self.read_transcript.return_value = self.old_text
        self.drive.search.return_value = [copy]
        result = self.run_drive()
        self.assertEqual((result["status"], result["output_format"]), ("skipped_existing", "google_doc"))
        self.assertNotIn("upgrade_candidate_model", result)
        self.update_transcript.assert_not_called()
        # Beside the original file, the copy is not a second result.
        self.drive.search.return_value = [copy, {**self.target, "title": "sample.txt"}]
        self.assertEqual(self.run_drive()["transcript_file_id"], self.target["id"])

    def test_moved_different_model_is_not_mistaken_for_requested_variant(self):
        self.find_transcripts_by_name.return_value = [dict(self.target, title="renamed.txt")]
        self.read_transcript.return_value = stamp_transcript("Gemini speech", self.sha,
            replace(self.metadata, provider="Google", model_id="gemini-3.5-transcribe")).encode()
        self.assertEqual(self.run_drive()["status"], "created")
        self.transcribe.assert_called_once()
        self.update_transcript.assert_not_called()

    def test_explicit_replacement_works_without_accessible_source_parent(self):
        self.source.pop("parentId")
        self.target["title"] = "renamed.md"
        self.target["mimeType"] = "text/markdown"
        result = self.run_drive(output_format="md", replace_existing=True, transcript_file_id=self.text_id)
        self.assertEqual(result["status"], "replaced")
        self.sibling_transcripts.assert_not_called()
        self.can_add_to_folder.assert_not_called()
        self.update_transcript.assert_called_once_with(self.target, self.new_text, "text/markdown")

    def test_trash_accepts_any_footer_and_refuses_everything_else(self):
        footer = self.old_text.decode()
        can = {"canTrash": True}
        files = {
            "plain": (dict(title="a.txt", mimeType="text/plain", capabilities=can), footer),
            "renamed": (dict(title="no extension", mimeType="text/plain", capabilities=can), footer),
            "noted": (dict(title="b.md", mimeType="application/octet-stream", capabilities=can), footer + "\nmy later note\n"),
            "doc": (dict(title="converted", mimeType="application/vnd.google-apps.document", capabilities=can),
                    "speech\n\n<!-- ScribeFlow SHA256: " + "a" * 64 + " -->\n\n  "),
            "notes": (dict(title="c.txt", mimeType="text/plain", capabilities=can), "about ScribeFlow SHA256"),
            "audio": (dict(title="d.m4a", mimeType="audio/mp4", capabilities=can), "\udcff\udcfe"),
            "gone": (dict(title="f.txt", mimeType="text/plain", trashed=True), None),
            "refused": (dict(title="g.txt", mimeType="text/plain"), footer),
        }
        self.file_metadata.side_effect = lambda file_id: dict(files[file_id][0], id=file_id, etag="v1")
        self.read_transcript.side_effect = lambda record: files[record["id"]][1].encode("utf-8", "surrogateescape")

        def write(tool, args):
            if args["fileId"] == "refused":
                raise DriveMCPError("no permission", reason="provider_tool_error")
            return {}

        self.drive.call.side_effect = write
        result = trash_transcripts(self.drive, ["refused", *files])
        self.assertEqual({item["transcript_file_id"]: item["status"] for item in result["files"]}, {
            "plain": "trashed", "renamed": "trashed", "noted": "trashed", "doc": "trashed", "gone": "trashed",
            "notes": "not_a_transcript", "audio": "not_a_transcript", "refused": "failed"})
        self.assertFalse(result["ok"])
        self.assertEqual([c.args for c in self.drive.call.call_args_list],
                         [("trash_file", {"fileId": x}) for x in ("refused", "plain", "renamed", "noted", "doc")])

    def test_same_title_recording_keeps_both_transcripts(self):
        other = stamp_transcript("Other speech", "b" * 64, replace(self.metadata, source_filename="sample.mp4"))
        self.sibling_transcripts.return_value = [self.target]
        self.read_transcript.return_value = other.encode()
        # The publication check looks only for the new name, which is free.
        self.sibling_transcripts.side_effect = lambda drive, source, names: (
            [self.target] if "sample.txt" in names else [])
        self.assertEqual(self.run_drive()["transcript_name"], "sample.m4a.txt")
        self.create_transcript.assert_called_once_with(self.folder, "sample.m4a.txt", self.new_text, "text/plain")
        self.update_transcript.assert_not_called()
        # An earlier version of this same file is not another recording.
        self.read_transcript.return_value = stamp_transcript("Old version", "b" * 64, self.metadata).encode()
        (self.root / "audio.m4a").unlink()
        with self.assertRaises(DriveTranscriptionError) as failure:
            self.run_drive()
        self.assertEqual(failure.exception.code, "destination_conflict")
        self.transcribe.assert_called_once()

    def test_video_is_deleted_after_extraction_and_keeps_its_identity(self):
        from unittest.mock import Mock
        from scribeflow.media import MediaError
        self.source["title"] = "sample.mov"
        marker = Mock()

        def extract(video, directory):
            self.assertEqual(video.read_bytes(), self.audio)
            sound = directory / "sound.m4a"
            sound.write_bytes(b"sound")
            return sound, "stream-copy"

        def engine(source, output_format, **kwargs):
            self.assertEqual([p.name for p in self.root.iterdir()], ["sound.m4a"])
            self.assertEqual((kwargs["origin"].sha256, kwargs["origin"].size_bytes), (self.sha, len(self.audio)))
            self.assertEqual(kwargs["source_filename"], "sample.mov")
            output = Path(source).with_suffix(".txt")
            output.write_bytes(self.new_text)
            return {"ok": True, "transcript": str(output), "model": "gpt-transcribe"}

        self.transcribe.side_effect = engine
        with patch("scribeflow.drive_transcription.extract_audio", side_effect=extract):
            self.assertEqual(self.run_drive(before_inference=marker)["transcript_name"], "sample.txt")
        marker.assert_called_once()
        with patch("scribeflow.drive_transcription.extract_audio", side_effect=MediaError("no_audio_track", "none")), \
             self.assertRaises(DriveTranscriptionError) as failure:
            self.run_drive(before_inference=marker)
        self.assertEqual(failure.exception.code, "no_audio_track")
        marker.assert_called_once()
        self.transcribe.assert_called_once()

    def test_same_name_conflict_or_temporary_candidate_error_never_bills(self):
        self.sibling_transcripts.return_value = [self.target]
        self.read_transcript.return_value = b"unrelated user file"
        with self.assertRaises(DriveTranscriptionError) as failure:
            self.run_drive()
        self.assertEqual(failure.exception.code, "destination_conflict")
        self.read_transcript.side_effect = DriveMCPError("unavailable")
        with self.assertRaises(DriveMCPError):
            self.run_drive(replace_existing=True)
        self.transcribe.assert_not_called()

    def test_source_change_after_transcription_prevents_publication(self):
        self.file_metadata.side_effect = [self.source, self.source, self.parent, {**self.source, "etag": "source-v2"}]
        with self.assertRaises(DriveTranscriptionError) as failure:
            self.run_drive()
        self.assertEqual(failure.exception.code, "source_changed")
        self.create_transcript.assert_not_called()

    def test_changed_replacement_is_not_overwritten(self):
        self.file_metadata.side_effect = [self.source, self.source, self.target, self.source,
                                          {**self.target, "etag": "text-v2"}]
        self.read_transcript.side_effect = [self.old_text, b"manual edit"]
        with self.assertRaises(DriveTranscriptionError) as failure:
            self.run_drive(replace_existing=True, transcript_file_id=self.text_id)
        self.assertEqual(failure.exception.code, "destination_changed")
        self.update_transcript.assert_not_called()

    def test_google_approval_required_during_read_prevents_paid_transcription(self):
        self.download_file.side_effect = DriveApprovalRequired("user approval required")
        with self.assertRaises(DriveApprovalRequired):
            self.run_drive()
        self.transcribe.assert_not_called()
        self.create_transcript.assert_not_called()

    def test_missing_etag_does_not_pay_or_write(self):
        self.source.pop("etag")
        with self.assertRaises(DriveTranscriptionError) as failure:
            self.run_drive()
        self.assertEqual(failure.exception.code, "missing_etag")
        self.transcribe.assert_not_called()

    def test_pre_inference_marker_failure_prevents_paid_call(self):
        from unittest.mock import Mock
        marker = Mock(side_effect=RuntimeError("checkpoint unavailable"))
        with self.assertRaises(RuntimeError):
            self.run_drive(before_inference=marker)
        marker.assert_called_once_with("txt")
        self.transcribe.assert_not_called()

    def test_source_changes_during_download_prevent_paid_transcription(self):
        self.file_metadata.side_effect = [self.source, {**self.source, "etag": "source-v2"}]
        with self.assertRaises(DriveTranscriptionError) as failure:
            self.run_drive()
        self.assertEqual(failure.exception.code, "source_changed")
        self.transcribe.assert_not_called()

    def test_uncertain_create_recovery_reads_exact_bytes_and_never_recreates(self):
        from scribeflow.drive_transcription import publish_prepared
        prepared = []
        self.run_drive(publish_callback=lambda drive, draft: prepared.append(draft) or {"ok": False})
        draft = prepared[0]
        with self.assertRaises(DriveTranscriptionError) as failure:
            publish_prepared(self.drive, draft, reconcile=True, verify_only=True)
        self.assertEqual(failure.exception.code, "publication_unconfirmed")
        self.create_transcript.assert_not_called()
        candidate = {**self.target, "fileSize": str(len(self.new_text))}
        self.sibling_transcripts.return_value = [candidate]
        self.read_transcript.return_value = self.new_text
        result = publish_prepared(self.drive, draft, reconcile=True, verify_only=True)
        self.assertEqual(result["transcript_file_id"], self.text_id)
        self.create_transcript.assert_not_called()
        self.transcribe.assert_called_once()

    def test_uncertain_revision_recovery_does_not_overwrite_manual_edits(self):
        from scribeflow.drive_transcription import publish_prepared
        prepared = []
        self.run_drive(replace_existing=True, transcript_file_id=self.text_id,
                       publish_callback=lambda drive, draft: prepared.append(draft) or {"ok": False})
        self.target["etag"] = "new-etag"
        self.read_transcript.return_value = b"manual edit"
        with self.assertRaises(DriveTranscriptionError):
            publish_prepared(self.drive, prepared[0], verify_only=True)
        self.update_transcript.assert_not_called()
        self.read_transcript.return_value = self.new_text
        self.assertEqual(publish_prepared(self.drive, prepared[0], verify_only=True)["transcript_file_id"], self.text_id)
        self.update_transcript.assert_not_called()
        self.transcribe.assert_called_once()
