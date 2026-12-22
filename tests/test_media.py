"""Videos: only the sound is transcribed, and nothing else remains. No API calls."""

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scribeflow.cache import clean_cache
from scribeflow.engine import inspect_audio
from scribeflow.media import MediaError, extract_audio
from scribeflow.pipeline import transcribe
from scribeflow.provenance import source_fingerprint, transcript_run, transcript_source_name

SOUND = ["-f", "lavfi", "-i", "sine=frequency=440:duration=2"]
PICTURE = ["-f", "lavfi", "-i", "testsrc=size=64x64:rate=5:duration=2"]


def make(path, *args):
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", *args, str(path)],
                   check=True, capture_output=True)
    return path


def video(path, audio_codec="aac", *args):
    return make(path, *PICTURE, *SOUND, "-map", "0:v", "-map", "1:a", "-c:v", "mpeg4", "-c:a", audio_codec, *args)


class MediaTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.uploads = []
        self.failure = None
        environment = patch.dict(os.environ, {"SCRIBEFLOW_CACHE_DIR": str(self.root / "cache")})
        environment.start()
        self.addCleanup(environment.stop)

    def send(self, client, audio, **kwargs):
        kinds = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(audio)],
                               capture_output=True, text=True, check=True).stdout.split()
        self.uploads.append((audio.suffix, kinds, audio.stat().st_size))
        if self.failure:
            raise self.failure
        return "spoken words", ["en"]

    def run_transcribe(self, source, **kwargs):
        adapter = SimpleNamespace(create_client=lambda: None, transcribe_chunk=self.send,
                                  confirmed_split_reason=lambda *a: None)
        with patch.dict("scribeflow.engine._ADAPTERS", {"OpenAI": adapter}):
            return transcribe(str(source), **kwargs)

    def test_sound_is_copied_or_converted_only_when_required(self):
        for name, codec, suffix, method in (
            ("a.mp4", "aac", ".m4a", "stream-copy"), ("a.mov", "aac", ".m4a", "stream-copy"),
            ("a.m4v", "aac", ".m4a", "stream-copy"), ("a.3gp", "aac", ".m4a", "stream-copy"),
            ("a.mkv", "flac", ".flac", "stream-copy"), ("a.avi", "libmp3lame", ".mp3", "stream-copy"),
            ("b.mkv", "libopus", ".webm", "stream-copy"), ("b.mov", "pcm_s16le", ".flac", "flac"),
            ("c.mkv", "ac3", ".m4a", "aac-128k"),
        ):
            with self.subTest(name=name, codec=codec):
                output, used = extract_audio(video(self.root / name, codec), self.work)
                self.assertEqual((output.suffix, used), (suffix, method))
                info = inspect_audio(output)
                self.assertEqual(info["audio_tracks"], 1)
                self.assertAlmostEqual(info["duration_seconds"], 2, delta=0.2)
                output.unlink()

    def test_ordinary_audio_and_cover_art_keep_the_original(self):
        self.assertIsNone(extract_audio(make(self.root / "a.mp4", *SOUND, "-c:a", "aac"), self.work))
        self.assertIsNone(extract_audio(self.root / "never-read.m4a", self.work))
        covered = make(self.root / "cover.mp4", *SOUND, "-f", "lavfi", "-i", "color=size=32x32", "-map", "0:a", "-map", "1:v",
                       "-frames:v", "1", "-c:a", "aac", "-c:v", "mjpeg", "-disposition:v:0", "attached_pic")
        self.assertIsNone(extract_audio(covered, self.work))

    def test_unusable_sound_stops_before_any_request_and_leaves_nothing(self):
        silent = make(self.root / "silent.mp4", *PICTURE, "-c:v", "mpeg4")
        double = make(self.root / "double.mov", *PICTURE, *SOUND, *SOUND, "-map", "0:v", "-map", "1:a", "-map", "2:a",
                      "-c:v", "mpeg4", "-c:a", "aac")
        broken = self.root / "broken.mkv"
        broken.write_bytes(b"not a video")
        for source, code in ((silent, "no_audio_track"), (double, "multiple_audio_tracks"), (broken, "unreadable_media")):
            with self.subTest(code=code), self.assertRaises(MediaError) as error:
                self.run_transcribe(source)
            self.assertEqual(error.exception.code, code)
            self.assertFalse(source.with_suffix(".txt").exists())
        self.assertEqual(self.uploads, [])
        self.assertEqual(list((self.root / "cache" / "downloads").iterdir()), [])

    def test_local_video_sends_sound_only_and_records_the_video(self):
        source = video(self.root / "meeting.mov")
        original = source.read_bytes()
        result = self.run_transcribe(source)
        text = (self.root / "meeting.txt").read_text()
        self.assertEqual(result["status"], "created")
        self.assertEqual([(s, k) for s, k, _ in self.uploads], [(".m4a", ["audio"])])
        self.assertEqual(source_fingerprint(text), hashlib.sha256(original).hexdigest())
        self.assertEqual(transcript_source_name(text), "meeting.mov")
        self.assertIn(f"Size: {len(original):,} bytes", text)
        self.assertEqual(transcript_run(text)["audio_extraction"], "stream-copy")
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual([p for area in ("jobs", "downloads") for p in (self.root / "cache" / area).glob("*")], [])
        self.assertEqual(self.run_transcribe(source)["status"], "skipped_existing")
        self.assertEqual(len(self.uploads), 1)

    def test_split_uses_the_size_of_the_sound(self):
        source = video(self.root / "large.mp4")
        with source.open("ab") as stream:  # A free atom stands for a large picture.
            stream.write((30_000_000).to_bytes(4, "big") + b"free" + bytes(30_000_000 - 8))
        self.run_transcribe(source)
        self.assertEqual(len(self.uploads), 1)
        self.assertLess(self.uploads[0][2], 100_000)

    def test_same_title_audio_and_video_keep_separate_transcripts(self):
        self.run_transcribe(make(self.root / "meeting.m4a", *SOUND, "-c:a", "aac"))
        first = (self.root / "meeting.txt").read_bytes()
        source = video(self.root / "meeting.mp4")
        self.assertEqual(self.run_transcribe(source)["transcript"], str(self.root / "meeting.mp4.txt"))
        self.assertEqual((self.root / "meeting.txt").read_bytes(), first)
        self.assertEqual(self.run_transcribe(source)["status"], "skipped_existing")
        self.assertEqual(len(self.uploads), 2)
        (self.root / "meeting.txt").write_text("personal notes")
        (self.root / "meeting.mp4.txt").unlink()
        self.assertEqual(self.run_transcribe(source)["status"], "unverified_existing")

    def test_failure_and_forced_kill_leave_no_audio(self):
        source = video(self.root / "meeting.mov")
        self.failure = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_transcribe(source, chunk_seconds=1, overlap_seconds=0)
        cache = self.root / "cache"
        media = [p for p in cache.rglob("*") if p.suffix in {".m4a", ".mov"}]
        self.assertEqual(media, [])
        job = next((cache / "jobs").iterdir())
        self.assertTrue((job / "attempts.json").is_file())
        # A forced kill skips cleanup, so the next run removes what it left.
        (job / "audio_chunks").mkdir(exist_ok=True)
        (job / "audio_chunks" / "0001.m4a").write_bytes(b"sound")
        left = cache / "downloads" / ("a" * 64)
        left.mkdir(parents=True)
        (left / "audio.mov").write_bytes(b"video")
        clean_cache(cache)
        self.assertFalse(left.exists() or (job / "audio_chunks").exists())
        self.assertTrue((job / "manifest.json").is_file())


if __name__ == "__main__":
    unittest.main()
