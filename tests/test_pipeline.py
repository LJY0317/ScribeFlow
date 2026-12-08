import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from filelock import FileLock

from scribeflow.cache import MAX_AGE_SECONDS, cache_stats, clean_cache, download_workspace
from scribeflow.pipeline import (
    _drive_file_id, assemble_transcript, cache_root, paths_for,
    transcribe,
)
from scribeflow.provenance import (
    TranscriptMetadata,
    source_fingerprint,
    stamp_transcript,
    strip_transcript_footer,
    transcript_model,
)


class FilePathTests(unittest.TestCase):
    def test_default_cache_stays_in_source_checkout(self):
        with patch.dict("os.environ", {"SCRIBEFLOW_CACHE_DIR": ""}):
            checkout = Path(__file__).resolve().parents[1]
            self.assertEqual(cache_root(), checkout / ".scribeflow" / "cache")

    def test_explicit_cache_location_overrides_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict("os.environ", {"SCRIBEFLOW_CACHE_DIR": directory}):
                self.assertEqual(cache_root(), Path(directory).resolve())

    def test_local_same_folder_and_stem(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "녹음.m4a"
            result = paths_for(str(source))
            self.assertEqual(result.transcript, str(source.resolve().with_suffix(".txt")))
            with self.assertRaises(ValueError):
                paths_for(str(source), str(Path(directory).parent / "other.txt"))

    def test_drive_id_and_url_resolution(self):
        file_id = "synthetic_drive_audio_file_0000001"
        self.assertEqual(_drive_file_id(f"https://drive.google.com/file/d/{file_id}/view"), file_id)
        self.assertEqual(_drive_file_id(f"https://drive.google.com/open?id={file_id}"), file_id)
        self.assertEqual(_drive_file_id(file_id), file_id)
        self.assertIsNone(_drive_file_id("/private/var/audio.m4a"))
        with patch("scribeflow.pipeline.local_drive") as drive:
            drive.return_value.metadata.return_value = {"id": file_id, "title": "recording.m4a"}
            result = paths_for(file_id)
        self.assertEqual(result.source, f"https://drive.google.com/file/d/{file_id}/view")
        self.assertEqual(result.transcript, "recording.txt")
        self.assertTrue(result.remote)
        drive.return_value.metadata.assert_called_once_with(file_id)

    def test_old_path_is_rejected_before_model_or_network(self):
        with patch("scribeflow.pipeline.local_drive") as drive:
            with self.assertRaises(ValueError):
                transcribe("gdrive:folder/recording.m4a")
            drive.assert_not_called()


def mocked_engine(source, directory, **kwargs):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "transcripts").mkdir(exist_ok=True)
    manifest = {
        "source_filename": source.name,
        "source_size": source.stat().st_size,
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "duration_seconds": 10,
        "model": kwargs.get("model", "gpt-transcribe"),
        "chunks": [{"index": 1, "start": 0, "end": 10}],
    }
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "transcripts" / "0001.txt").write_text("테스트 전사문\n", encoding="utf-8")
    return directory


class PipelineTests(unittest.TestCase):
    def test_markdown_transcription_preserves_audio_and_has_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio = root / "conversation.m4a"
            audio.write_bytes(b"unchanged synthetic audio")
            with patch("scribeflow.pipeline.cache_root", return_value=root / "cache"), \
                 patch("scribeflow.pipeline.transcribe_file", side_effect=mocked_engine):
                result = transcribe(str(audio), output_format="md", source_drive_file_id="source_" + "a" * 25)
                repeated = transcribe(str(audio), output_format="md")
            markdown = audio.with_suffix(".md")
            self.assertEqual(result["status"], "created")
            self.assertEqual(repeated["status"], "skipped_existing")
            self.assertEqual(result["transcript"], str(markdown.resolve()))
            self.assertFalse(audio.with_suffix(".txt").exists())
            self.assertEqual(audio.read_bytes(), b"unchanged synthetic audio")
            content = markdown.read_text(encoding="utf-8")
            self.assertTrue(content.startswith("## [00:00:00–00:00:10]\n"))
            self.assertEqual(source_fingerprint(content), hashlib.sha256(audio.read_bytes()).hexdigest())
            from scribeflow.quality import comparable_text
            self.assertEqual(comparable_text(content), comparable_text("테스트 전사문"))
            from scribeflow.provenance import transcript_run
            run = transcript_run(content)
            self.assertEqual(run["output_format"], "md")
            self.assertEqual(run["source_drive_file_id"], "source_" + "a" * 25)
            # Legacy-style cache fixture has no paid-attempt journal.
            self.assertIsNone(run["api_request_count"])
            self.assertIsNone(run["fallback_count"])
            self.assertEqual(run["requests"][0]["outcome"], "cached_untracked")

    def test_local_gemini_detail_has_separate_filename_and_provenance(self):
        from scribeflow.provenance import transcript_detail
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio = root / "conversation.m4a"
            audio.write_bytes(b"synthetic audio")
            original = audio.with_suffix(".txt")
            original.write_text("unchanged prior transcript")
            with patch("scribeflow.pipeline.cache_root", return_value=root / "cache"), \
                 patch("scribeflow.pipeline.transcribe_file", side_effect=mocked_engine) as engine:
                result = transcribe(str(audio), model="gemini-3.5-transcribe", detail="speakers")
                repeated = transcribe(str(audio), model="gemini-3.5-transcribe", detail="speakers")
            result_path = Path(result["transcript"])
            self.assertEqual(result_path.name, "conversation (gemini-3.5-transcribe, speakers).txt")
            self.assertEqual(result["status"], "created")
            self.assertEqual(repeated["status"], "skipped_existing")
            self.assertEqual(transcript_detail(result_path.read_text()), "speakers")
            self.assertEqual(original.read_text(), "unchanged prior transcript")
            engine.assert_called_once()

    def test_output_format_must_match_requested_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "conversation.m4a"
            audio.write_bytes(b"audio")
            self.assertEqual(paths_for(str(audio), output_format="md").transcript,
                             str(audio.with_suffix(".md").resolve()))
            with self.assertRaises(ValueError):
                paths_for(str(audio), str(audio.with_suffix(".md")))
            with self.assertRaises(ValueError):
                transcribe(str(audio), output_format="html")
            with patch("scribeflow.pipeline.transcribe_file") as engine:
                with self.assertRaises(ValueError):
                    transcribe(str(audio), keywords=("<invalid>",))
                engine.assert_not_called()

    def test_drive_id_delegates_to_common_mcp_workflow(self):
        audio_id = "audio_test_123456789012345"
        transcript_id = "transcript_test_123456789012"
        with tempfile.TemporaryDirectory() as directory, \
             patch("scribeflow.pipeline.cache_root", return_value=Path(directory)), \
             patch("scribeflow.pipeline.local_drive") as local, \
             patch("scribeflow.drive_transcription.transcribe_drive", return_value={
                 "ok": True, "status": "upgraded", "transcript_file_id": transcript_id,
                 "url": "https://drive.google.com/file/d/" + transcript_id + "/view",
             }) as drive:
            result = transcribe(audio_id)
            self.assertEqual(result["status"], "upgraded")
            self.assertEqual(result["transcript_file_id"], transcript_id)
            self.assertEqual(drive.call_args.args[:2], (local.return_value.credential, audio_id))
            self.assertFalse(drive.call_args.args[2].exists())
            self.assertEqual(drive.call_args.kwargs["elicitation_handler"], local.return_value.elicitation_handler)
            self.assertEqual(drive.call_args.kwargs["binary_transfer"], local.return_value.binary_transfer)

    def test_drive_custom_output_filename_is_passed_to_shared_workflow(self):
        audio_id = "audio_test_123456789012345"
        with tempfile.TemporaryDirectory() as directory, \
             patch("scribeflow.pipeline.cache_root", return_value=Path(directory)), \
             patch("scribeflow.pipeline.local_drive"), \
             patch("scribeflow.drive_transcription.transcribe_drive", return_value={
                 "ok": True, "status": "created", "transcript_name": "selected.md",
             }) as drive:
            result = transcribe(audio_id, "selected.md", output_format="md")
            self.assertEqual(result["transcript"], "selected.md")
            self.assertEqual(drive.call_args.kwargs["output_name"], "selected.md")

    def test_local_known_model_upgrade_preserves_existing_format_and_then_reuses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio = root / "sample.m4a"
            audio.write_bytes(b"recording")
            old = root / "sample.md"
            old.write_text(stamp_transcript("legacy speech", hashlib.sha256(audio.read_bytes()).hexdigest(),
                TranscriptMetadata(audio.name, 9, 10, "OpenAI", "whisper-1", datetime.now(timezone.utc))), encoding="utf-8")
            with patch.dict(os.environ, {"SCRIBEFLOW_TRANSCRIPTION_MODEL": "gpt-transcribe"}), \
                 patch("scribeflow.pipeline.cache_root", return_value=root / "cache"), \
                 patch("scribeflow.pipeline.transcribe_file", side_effect=mocked_engine) as engine:
                result = transcribe(str(audio))
                repeated = transcribe(str(audio))
            self.assertEqual(result["status"], "upgraded")
            self.assertEqual(result["previous_model"], "whisper-1")
            self.assertEqual(result["output_format"], "md")
            self.assertEqual(transcript_model(old.read_text())["model_id"], "gpt-transcribe")
            self.assertFalse(audio.with_suffix(".txt").exists())
            self.assertEqual(repeated["status"], "skipped_existing")
            engine.assert_called_once()

    def test_local_edited_old_model_transcript_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio = root / "sample.m4a"
            audio.write_bytes(b"recording")
            text = audio.with_suffix(".txt")
            edited = stamp_transcript("legacy speech", hashlib.sha256(audio.read_bytes()).hexdigest(),
                TranscriptMetadata(audio.name, 9, 10, "OpenAI", "whisper-1", datetime.now(timezone.utc))).replace("legacy speech", "human correction")
            text.write_text(edited, encoding="utf-8")
            with patch.dict(os.environ, {"SCRIBEFLOW_TRANSCRIPTION_MODEL": "gpt-transcribe"}), \
                 patch("scribeflow.pipeline.cache_root", return_value=root / "cache"), \
                 patch("scribeflow.pipeline.transcribe_file") as engine:
                self.assertEqual(transcribe(str(audio))["status"], "skipped_existing")
            self.assertEqual(text.read_text(), edited)
            engine.assert_not_called()

    def test_concurrent_different_settings_only_call_model_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "recording.m4a"
            source.write_bytes(b"original")
            cache = root / "cache"
            calls = []
            call_guard = threading.Lock()

            def engine(source_path, job_dir, **kwargs):
                with call_guard:
                    calls.append(tuple(kwargs.get("keywords", ())))
                time.sleep(0.06)
                return mocked_engine(source_path, job_dir, **kwargs)

            with patch("scribeflow.pipeline.cache_root", return_value=cache):
                with patch("scribeflow.pipeline.transcribe_file", side_effect=engine):
                    def run(keyword):
                        return transcribe(str(source), keywords=(keyword,))

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results = list(pool.map(run, ["a", "b"]))
            self.assertEqual(len(calls), 1)
            self.assertEqual(
                sorted(x["status"] for x in results),
                ["created", "skipped_existing"],
            )
            self.assertEqual(cache_stats(cache)["jobs"], 0)

    def test_multi_chunk_output_labels_original_audio_ranges(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "transcripts").mkdir()
            chunks = [
                {"index": 1, "start": 0, "end": 120},
                {"index": 2, "start": 117.7, "end": 200.2},
            ]
            (root / "transcripts" / "0001.txt").write_text(
                "질문이 있습니다.\n", encoding="utf-8"
            )
            (root / "transcripts" / "0002.txt").write_text(
                "네, 말씀하세요.\n", encoding="utf-8"
            )
            text, languages = assemble_transcript(root, chunks)
            self.assertEqual(
                text,
                "[00:00:00–00:02:00]\n질문이 있습니다.\n\n"
                "[00:01:57–00:03:21]\n네, 말씀하세요.\n",
            )
            self.assertEqual(languages, ())

    def test_one_final_text_and_no_intermediates_after_success(self):
        with tempfile.TemporaryDirectory() as directory:
            location = Path(directory)
            audio = location / "recording.m4a"
            audio.write_bytes(b"do-not-edit-source")
            cache = location / "private-cache"
            with patch("scribeflow.pipeline.cache_root", return_value=cache):
                with patch("scribeflow.pipeline.transcribe_file", side_effect=mocked_engine) as engine:
                    result = transcribe(str(audio))
                    self.assertEqual(result["status"], "created")
                    self.assertEqual(result["transcript"], str((location / "recording.txt").resolve()))
                    transcript = (location / "recording.txt").read_text(encoding="utf-8")
                    self.assertEqual(
                        strip_transcript_footer(transcript).strip(),
                        "[00:00:00–00:00:10]\n테스트 전사문",
                    )
                    self.assertEqual(
                        source_fingerprint(transcript),
                        hashlib.sha256(b"do-not-edit-source").hexdigest(),
                    )
                    self.assertEqual(audio.read_bytes(), b"do-not-edit-source")
                    self.assertEqual(cache_stats(cache)["jobs"], 0)
                    self.assertEqual(transcribe(str(audio))["status"], "skipped_existing")
                    self.assertEqual(engine.call_count, 1)

    def test_failed_work_is_reusable_until_success(self):
        with tempfile.TemporaryDirectory() as directory:
            location = Path(directory)
            source = location / "recording.m4a"
            source.write_bytes(b"original")
            cache = location / "private-cache"

            def fail_after_partial(source, output, **kwargs):
                mocked_engine(source, output, **kwargs)
                raise RuntimeError("simulated API interruption")

            with patch("scribeflow.pipeline.cache_root", return_value=cache):
                with patch("scribeflow.pipeline.transcribe_file", side_effect=fail_after_partial):
                    with self.assertRaises(RuntimeError):
                        transcribe(str(source))
                self.assertEqual(cache_stats(cache)["jobs"], 1)
                self.assertFalse((location / "recording.txt").exists())
                with patch("scribeflow.pipeline.transcribe_file", side_effect=mocked_engine):
                    transcribe(str(source))
                self.assertEqual(cache_stats(cache)["jobs"], 0)
                self.assertTrue((location / "recording.txt").exists())

    def test_download_cache_is_counted_and_orphan_is_removed_without_touching_active(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = "a" * 64
            orphan = root / "downloads" / ("b" * 64)
            orphan.mkdir(parents=True)
            (orphan / "audio.wav").write_bytes(b"orphan")
            with download_workspace(root, key) as active:
                (active / "audio.wav").write_bytes(b"active")
                self.assertEqual(cache_stats(root), {"jobs": 2, "bytes": 12})
                self.assertEqual(clean_cache(root)["removed_jobs"], 1)
                self.assertTrue(active.exists())
                self.assertFalse(orphan.exists())
            self.assertEqual(cache_stats(root), {"jobs": 0, "bytes": 0})

    def test_clean_only_expired_owned_jobs_not_active(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = "a" * 64
            job = root / "jobs" / key
            job.mkdir(parents=True)
            (job / "manifest.json").write_text('{"schema":1}', encoding="utf-8")
            old_time = time.time() - MAX_AGE_SECONDS - 1000
            os.utime(job, (old_time, old_time))
            lock_path = root / "locks" / (key + ".lock")
            lock_path.parent.mkdir(parents=True)
            with FileLock(str(lock_path)):
                self.assertEqual(clean_cache(root)["removed_jobs"], 0)
            self.assertEqual(clean_cache(root)["removed_jobs"], 1)
            self.assertFalse(job.exists())


if __name__ == "__main__":
    unittest.main()
