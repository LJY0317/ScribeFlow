"""Cross-feature smoke tests with synthetic audio and a fake OpenAI client.

No real OpenAI API, Google Cloud resources, credentials or user files are used.
"""

import hashlib
import base64
import io
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from contextlib import nullcontext
from unittest.mock import Mock, patch

from scribeflow.pipeline import transcribe
from scribeflow.provenance import source_fingerprint
from scribeflow.quality import compare_transcripts
from scribeflow.cloud_worker import run_job
from scribeflow.drive_mcp import DriveMCP
from scribeflow.engine import hash_file
from scribeflow.models import RequestLimits, OPENAI_MODEL, model_limits

MAX_UPLOAD_BYTES = model_limits(OPENAI_MODEL).max_bytes
CHUNK_TARGET_BYTES = model_limits(OPENAI_MODEL).target_bytes
from scribeflow.linked_drive import DriveCredential


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class IntegratedTranscriptionTests(unittest.TestCase):
    def synthetic_audio(self, directory: Path, suffix: str, duration: int = 12) -> Path:
        source = directory / ("test-recording" + suffix)
        codec = "libmp3lame" if suffix == ".mp3" else "aac"
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i",
                f"sine=frequency=660:sample_rate=44100:duration={duration}",
                "-c:a", codec, "-b:a", "160k", str(source),
            ],
            capture_output=True, check=True, text=True,
        )
        return source

    def fake_client(self, captured, language_responses=()):
        responses = iter(language_responses)

        def create(*, file, **payload):
            captured.append({
                "name": Path(file.name).name,
                "body": file.read(),
                "request": payload,
            })
            return SimpleNamespace(
                text=f"전사 구간 {len(captured)}", languages=next(responses, []),
            )
        return SimpleNamespace(
            audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)),
        )

    def test_small_original_skipped_on_repeat_and_evaluable(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            audio = self.synthetic_audio(root, ".m4a", duration=5)
            original = audio.read_bytes()
            captured = []
            with patch("scribeflow.pipeline.cache_root", return_value=root / "cache"):
                with patch("scribeflow.openai_transcribe.get_api_key", return_value="test"):
                    client = self.fake_client(
                        captured, ([SimpleNamespace(code="ko"), SimpleNamespace(code="en")],),
                    )
                    with patch("openai.OpenAI", return_value=client):
                        created = transcribe(
                            str(audio), keywords=("대인접수",),
                            prompt="보험 통화",
                        )
                        reused = transcribe(str(audio), output_format="md")
            self.assertEqual(created["status"], "created")
            self.assertEqual(reused["status"], "skipped_existing")
            self.assertEqual(reused["output_format"], "txt")
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["body"], original)
            self.assertEqual(captured[0]["name"], audio.name)
            self.assertEqual(captured[0]["request"]["keywords"], ["대인접수"])
            self.assertEqual(captured[0]["request"]["prompt"], "보험 통화")
            self.assertEqual(audio.read_bytes(), original)
            text = audio.with_suffix(".txt").read_text(encoding="utf-8")
            self.assertTrue(text.startswith("[00:00:00–00:00:05]\n전사 구간 1\n"))
            self.assertEqual(source_fingerprint(text), hashlib.sha256(original).hexdigest())
            self.assertIn(
                'Source: "test-recording.m4a" | Duration: 0:00:05'
                f" | Size: {len(original):,} bytes | Detected languages: ko, en",
                text,
            )
            self.assertIn(" | Provider: OpenAI | Model ID: gpt-transcribe | Snapshot: 미공개", text)
            self.assertIn(" | Transcript SHA256: " + hashlib.sha256(
                text.split("<!-- ScribeFlow Metadata:", 1)[0].encode("utf-8")
            ).hexdigest(), text)
            self.assertIn("Detected languages: ko, en", text)
            score = compare_transcripts("전사 구간 1", text, text)
            self.assertEqual(score["baseline"]["cer"], 0)
            self.assertEqual(score["candidate"]["cer"], 0)

    def test_large_stream_copy_chunks_publish_only_one_txt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            audio = self.synthetic_audio(root, ".mp3")
            original = audio.read_bytes()
            captured = []
            with patch("scribeflow.engine.model_limits", return_value=RequestLimits(80_000, 70_000)):
                with patch("scribeflow.pipeline.cache_root", return_value=root / "cache"):
                    with patch("scribeflow.openai_transcribe.get_api_key", return_value="test"):
                        client = self.fake_client(
                            captured,
                            ([{"code": "ko"}], [{"code": "en"}, {"code": "ko"}, {"code": "ja"}]),
                        )
                        with patch("openai.OpenAI", return_value=client) as connect:
                            with patch(
                                "scribeflow.pipeline._publish_local",
                                side_effect=OSError("interrupted write"),
                            ):
                                with self.assertRaisesRegex(OSError, "interrupted write"):
                                    transcribe(str(audio))
                            result = transcribe(str(audio))
                            connect.assert_called_once()
            self.assertEqual(result["status"], "created")
            self.assertGreater(len(captured), 1)
            self.assertTrue(all(
                0 < len(item["body"]) <= 70_000 for item in captured
            ))
            self.assertTrue(all(
                item["name"].endswith(".mp3") for item in captured
            ))
            self.assertEqual(audio.read_bytes(), original)
            text_file = audio.with_suffix(".txt")
            self.assertEqual(
                source_fingerprint(text_file.read_text(encoding="utf-8")),
                hashlib.sha256(original).hexdigest(),
            )
            # Every submitted chunk generated one recognized segment.
            transcript = text_file.read_text(encoding="utf-8")
            self.assertIn(f"Size: {len(original):,} bytes", transcript)
            self.assertIn("Detected languages: ko, en, ja", transcript)
            self.assertEqual(
                sum(line.startswith("[") for line in transcript.splitlines()),
                len(captured),
            )
            for index in range(1, len(captured) + 1):
                self.assertIn(f"전사 구간 {index}", transcript)
            reference = " ".join(f"전사 구간 {index}" for index in range(1, len(captured) + 1))
            self.assertEqual(compare_transcripts(reference, transcript, transcript)["candidate"]["cer"], 0)
            self.assertEqual(
                {p.name for p in root.glob("*.txt")},
                {text_file.name},
            )


class SyntheticDrive:
    """Fake network boundary only: real DriveMCP, worker, engine and publication."""

    source_id = "audio_" + "a" * 25
    folder_id = "folder_" + "b" * 25
    text_id = "text_" + "c" * 25

    def __init__(self, source):
        self.source = source
        self.records = {
            self.source_id: {"id": self.source_id, "title": source.name, "parentId": self.folder_id,
                             "mimeType": "audio/wav", "fileSize": str(source.stat().st_size), "etag": "audio-v1"},
            self.folder_id: {"id": self.folder_id, "mimeType": "application/vnd.google-apps.folder",
                             "capabilities": {"canAddChildren": True}},
        }
        self.text = None
        self.creates = 0

    def download(self, drive, record, destination):
        if record != self.records[self.source_id]:
            raise AssertionError("Unexpected synthetic source")
        shutil.copyfile(self.source, destination)
        return hash_file(destination)

    def call(self, drive, tool, args, **kwargs):
        if tool == "get_file_metadata":
            return dict(self.records[args["fileId"]])
        if tool == "search_files":
            return {"files": [dict(record) for key, record in self.records.items()
                              if key == self.text_id and "title = '" + record["title"] + "'" in args["query"]]}
        if tool == "create_file":
            if self.text is not None or args["parentId"] != self.folder_id:
                raise AssertionError("Duplicate or misplaced publication")
            self.creates += 1
            self.text = args["textContent"].encode("utf-8")
            record = {"id": self.text_id, "title": args["title"], "parentId": self.folder_id,
                      "mimeType": args["contentMimeType"], "fileSize": str(len(self.text)),
                      "etag": "text-v1", "capabilities": {"canEdit": True}}
            self.records[self.text_id] = record
            return dict(record)
        if tool == "download_file_content" and args["fileId"] == self.text_id:
            return {"id": self.text_id, "content": base64.b64encode(self.text).decode("ascii")}
        raise AssertionError("Unexpected synthetic Drive tool: " + tool)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class DriveByteLimitContractTests(unittest.TestCase):
    """Exercise the actual 25 MB limit through the migrated Drive workflow."""

    def fixture(self, directory, seconds, rate, silence=None):
        source = directory / "recording.wav"
        with wave.open(str(source), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(rate)
            for second in range(seconds):
                # Distinct second markers make lost/duplicated PCM observable.
                amp = 8000 + second
                frame = (b"\0\0\0\0" if silence and silence[0] <= second < silence[1]
                         else struct.pack("<hh", amp, -amp))
                stream.writeframesraw(frame * (rate // 2))
        return source

    def capture_client(self, uploads):
        def create(*, file, **payload):
            data = file.read()
            self.assertLessEqual(len(data), MAX_UPLOAD_BYTES)
            self.assertEqual(payload["model"], "gpt-transcribe")
            with wave.open(io.BytesIO(data), "rb") as stream:
                uploads.append((len(data), hashlib.sha256(data).hexdigest(), stream.getparams(),
                                stream.readframes(stream.getnframes())))
            return SimpleNamespace(text=f"Synthetic transcript {len(uploads)}.", languages=[{"code": "ko"}])
        return SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))

    def check_published(self, drive, output_format, uploads, expected_hash):
        self.assertEqual(drive.creates, 1)
        self.assertEqual(drive.records[drive.text_id]["title"], "recording." + output_format)
        self.assertEqual(drive.records[drive.text_id]["parentId"], drive.folder_id)
        text = drive.text.decode("utf-8")
        self.assertEqual(source_fingerprint(text), expected_hash)
        for i in range(1, len(uploads) + 1):
            self.assertIn(f"Synthetic transcript {i}.", text)

    def test_long_under_25mb_drive_audio_uploads_original_once(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.fixture(root, 1200, 8000)
            self.assertLess(source.stat().st_size, MAX_UPLOAD_BYTES)
            before = hash_file(source)
            drive, uploads = SyntheticDrive(source), []
            credential = DriveCredential("synthetic", 0)
            adapter = DriveMCP(credential, binary_transfer=drive)
            url = "https://drive.google.com/file/d/" + drive.source_id + "/view"
            with patch.object(DriveMCP, "call", autospec=True, side_effect=drive.call), \
                 patch("scribeflow.pipeline.local_drive", return_value=adapter), \
                 patch("scribeflow.pipeline.cache_root", return_value=root / "cache"), \
                 patch("scribeflow.openai_transcribe.get_api_key", return_value="synthetic"), \
                 patch("openai.OpenAI", return_value=self.capture_client(uploads)):
                result = transcribe(url, output_format="md")
                reused = transcribe(url, output_format="txt")
            self.assertEqual(result["status"], "created")
            self.assertEqual(reused["status"], "skipped_existing")
            self.assertEqual(reused["transcript_file_id"], result["transcript_file_id"])
            self.assertEqual(len(uploads), 1)
            self.assertEqual(uploads[0][1], before)
            self.assertEqual(hash_file(source), before)
            self.check_published(drive, "md", uploads, before)

    def test_over_25mb_remote_worker_preserves_pcm_and_boundary_policy(self):
        for silence in (None, (615, 625)):
            with self.subTest(silence=silence), tempfile.TemporaryDirectory() as folder:
                source = self.fixture(Path(folder), 1000, 16000, silence)
                self.assertGreater(source.stat().st_size, MAX_UPLOAD_BYTES)
                before = hash_file(source)
                drive, uploads = SyntheticDrive(source), []
                env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(Path.home()),
                       "SCRIBEFLOW_SOURCE_FILE_ID": drive.source_id, "SCRIBEFLOW_LINKED_DRIVE_ENVELOPE": "synthetic",
                       "SCRIBEFLOW_REQUEST_OWNER": "synthetic-owner", "OPENAI_API_KEY": "synthetic",
                        "SCRIBEFLOW_REMOTE_TRANSFER": "official-cli",
                       "SCRIBEFLOW_GWSCLI_PROFILES": '{"synthetic-owner":"native-profile"}'}
                credential = DriveCredential("synthetic", 0)
                with patch.dict(os.environ, env, clear=True), \
                     patch("scribeflow.cloud_worker._job_authorization", return_value=nullcontext(Mock())), \
                     patch("scribeflow.cloud_worker.DriveCredential.open", return_value=credential), \
                     patch("scribeflow.cloud_worker.CloudWorkspaceTransfer", return_value=drive), \
                     patch.object(DriveMCP, "call", autospec=True, side_effect=drive.call), \
                     patch("openai.OpenAI", return_value=self.capture_client(uploads)):
                    result = run_job()
                    reused = run_job()
                self.assertEqual(result["status"], "created")
                self.assertEqual(reused["status"], "skipped_existing")
                self.assertEqual(len(uploads), 2)
                self.assertTrue(all(0 < item[0] <= CHUNK_TARGET_BYTES for item in uploads))
                self.assertTrue(all(item[2].sampwidth == 2 and item[2].framerate == 16000
                                    and item[2].nchannels == 1 for item in uploads))
                with wave.open(str(source), "rb") as stream:
                    original = stream.readframes(stream.getnframes())
                first, last = uploads[0][3], uploads[1][3]
                overlap = len(first) + len(last) - len(original)
                if silence is None:
                    self.assertGreaterEqual(overlap, 2.8 * 16000 * 2)
                    self.assertLessEqual(overlap, 3.2 * 16000 * 2)
                    self.assertEqual(first[-overlap:], last[:overlap])
                else:
                    self.assertEqual(overlap, 0)
                    cut = len(first) / (16000 * 2)
                    self.assertTrue(silence[0] <= cut <= silence[1])
                self.assertEqual(first + last[overlap:], original)
                self.assertEqual(hash_file(source), before)
                self.check_published(drive, "txt", uploads, before)


if __name__ == "__main__":
    unittest.main()
