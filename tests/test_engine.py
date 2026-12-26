import errno
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from scribeflow.engine import (
    auto_chunk_seconds, clock, plan_chunks,
    plan_audio_chunks, prepare_stream_copy_chunks, publish_prepared_chunk,
    transcribe_file,
)
from scribeflow.credentials import get_api_key
from scribeflow.models import RequestLimits, OPENAI_MODEL, model_limits

MAX_UPLOAD_BYTES = model_limits(OPENAI_MODEL).max_bytes


class ChunkTests(unittest.TestCase):
    def test_silence_cut_prevents_overlap_and_preserves_order(self):
        with patch("scribeflow.engine.detect_silence_cut", return_value=96.0):
            chunks = plan_audio_chunks(Path("test.wav"), 175, 100, 3)
        self.assertEqual([(c.start, c.end) for c in chunks], [(0, 96), (96, 175)])

    def test_active_speech_keeps_overlap(self):
        with patch("scribeflow.engine.detect_silence_cut", return_value=None):
            chunks = plan_audio_chunks(Path("test.wav"), 175, 100, 3)
        self.assertEqual([(c.start, c.end) for c in chunks], [(0, 100), (97, 175)])

    def test_no_chunk_exceeds_budget(self):
        with patch("scribeflow.engine.detect_silence_cut", return_value=None):
            chunks = plan_audio_chunks(Path("test.wav"), 201, 100, 3)
        self.assertTrue(all(c.duration <= 100 for c in chunks))

    def test_auto_plan_keeps_recording_in_one_chunk(self):
        self.assertEqual(len(plan_chunks(1426.09, auto_chunk_seconds(1426.09, 8_000_000), 3)), 1)

    def test_short_file(self):
        chunks = plan_chunks(25)
        self.assertEqual(len(chunks), 1)
        self.assertEqual((chunks[0].start, chunks[0].end), (0, 25))

    def test_overlap_and_last_chunk(self):
        chunks = plan_chunks(1230, 600, 3)
        self.assertEqual(chunks[0].start, 0)
        self.assertEqual(chunks[-1].end, 1230)
        for previous, current in zip(chunks, chunks[1:]):
            self.assertAlmostEqual(previous.end - current.start, 3)

    def test_no_tiny_tail(self):
        chunks = plan_chunks(603, 600, 3)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].end, 603)

    def test_invalid_config(self):
        with self.assertRaises(ValueError):
            plan_chunks(100, 0, 0)
        with self.assertRaises(ValueError):
            plan_chunks(100, 20, 6)

    def test_clock(self):
        self.assertEqual(clock(3661), "01:01:01")


class CredentialsTests(unittest.TestCase):
    def test_explicit_env_has_priority(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fake-for-test"}):
            self.assertEqual(get_api_key(), "fake-for-test")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class LosslessAudioTests(unittest.TestCase):
    def make_audio(self, directory: Path, suffix: str, duration: int = 12) -> Path:
        source = directory / ("recording" + suffix)
        codec = "libmp3lame" if suffix == ".mp3" else "aac"
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i",
                f"sine=frequency=440:sample_rate=44100:duration={duration}",
                "-c:a", codec, "-b:a", "160k", str(source),
            ],
            check=True, capture_output=True, text=True,
        )
        return source

    def fake_client(self, captured: list[tuple[str, bytes]]):
        def create(*, file, **payload):
            captured.append((Path(file.name).suffix, file.read()))
            self.assertEqual(payload["model"], "gpt-transcribe")
            return SimpleNamespace(text="테스트 전사 결과.", _request_id="req_example",
                usage=SimpleNamespace(input_tokens=10, output_tokens=3, total_tokens=13,
                    input_token_details=SimpleNamespace(audio_tokens=8, text_tokens=2)))
        return SimpleNamespace(
            audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create))
        )

    def test_direct_upload_sends_identical_original_m4a(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".m4a")
            original = source.read_bytes()
            captured = []
            with patch("scribeflow.openai_transcribe.get_api_key", return_value="test"):
                with patch("openai.OpenAI", return_value=self.fake_client(captured)):
                    transcribe_file(source, root / "output")
            self.assertEqual(captured, [(".m4a", original)])
            self.assertEqual(source.read_bytes(), original)
            self.assertFalse(list((root / "output" / "audio_chunks").iterdir()))
            manifest = json.loads((root / "output" / "manifest.json").read_text())
            self.assertEqual(manifest["encoding"], "original")
            self.assertEqual(len(manifest["chunks"]), 1)
            from scribeflow.pipeline import collect_run_metadata
            run = collect_run_metadata(root / "output", manifest, output_format="txt", elapsed_seconds=1.5)
            self.assertEqual((run["language"], run["keywords"], run["prompt"], run["detail"]),
                             ("auto", [], "", "plain"))
            self.assertEqual((run["api_request_count"], run["fallback_count"]), (1, 0))
            request = run["requests"][0]
            self.assertEqual(request["audio_size_bytes"], len(original))
            self.assertEqual(request["request_id"], "req_example")
            self.assertEqual(request["usage"]["input_token_details"], {"audio_tokens": 8, "text_tokens": 2})
            self.assertEqual(request["usage"]["total_tokens"], 13)

    def test_revocation_between_chunks_stops_additional_paid_requests(self):
        from unittest.mock import Mock
        from scribeflow.cloud_grant import ConnectionRevoked
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".m4a", duration=12)
            captured = []
            check = Mock(side_effect=[None, ConnectionRevoked("revoked")])
            with patch("scribeflow.engine.detect_silence_cut", return_value=None), \
                 patch("scribeflow.openai_transcribe.get_api_key", return_value="test"), \
                 patch("openai.OpenAI", return_value=self.fake_client(captured)):
                with self.assertRaises(ConnectionRevoked):
                    transcribe_file(source, root / "output", chunk_seconds=5, overlap_seconds=0, before_request=check)
            self.assertEqual(len(captured), 1)
            self.assertEqual(check.call_count, 2)
            journal = json.loads((root / "output" / "attempts.json").read_text())
            self.assertEqual(list(journal), ["0001"])

    def test_gemini_provider_preserves_original_bytes_and_uses_native_config(self):
        from google.genai import types
        from scribeflow.gemini_transcribe import MODEL
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".m4a", duration=3)
            original = source.read_bytes()
            response = types.GenerateContentResponse(
                response_id="gemini-result-1", model_version=MODEL,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=100, candidates_token_count=12, total_token_count=112),
                candidates=[types.Candidate(
                finish_reason="STOP",
                content=types.Content(parts=[types.Part(
                    text="테스트 결과",
                    audio_transcription=types.Transcription(text="테스트 결과", language_code="ko-KR"),
                )]),
            )])
            with patch("scribeflow.openai_transcribe.get_api_key") as key, \
                 patch("scribeflow.gemini_transcribe.create_client") as create:
                generate = create.return_value.models.generate_content
                generate.return_value = response
                transcribe_file(source, root / "output", model=MODEL, language="ko", keywords=("OAuth",))
                key.assert_not_called()
                generate.assert_called_once()
                request = generate.call_args.kwargs
                self.assertEqual(request["model"], MODEL)
                self.assertEqual(request["contents"][0].inline_data.data, original)
                config = request["config"].audio_transcription_config
                self.assertEqual(config.mode.value, "VERBATIM")
                self.assertEqual(config.language_codes, ["ko-KR"])
                self.assertEqual(config.custom_vocabulary, ["OAuth"])
                cached = json.loads((root / "output" / "transcripts" / "0001.json").read_text())
                self.assertEqual(cached["text"], "테스트 결과")
                self.assertEqual(cached["languages"], ["ko-KR"])
                self.assertEqual(cached["request"]["response_id"], "gemini-result-1")
                self.assertEqual(cached["request"]["model_version"], MODEL)
                self.assertEqual(cached["request"]["usage"], {
                    "prompt_token_count": 100, "candidates_token_count": 12, "total_token_count": 112})
                transcribe_file(source, root / "output", model=MODEL, language="ko", keywords=("OAuth",))
                generate.assert_called_once()
            self.assertEqual(source.read_bytes(), original)

    def test_gemini_conservative_cap_applies_below_byte_limit(self):
        from google.genai import types
        from scribeflow.gemini_transcribe import MODEL
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.make_audio(root, ".m4a", duration=260)
            original = source.read_bytes()
            self.assertLess(len(original), MAX_UPLOAD_BYTES)
            response = types.GenerateContentResponse(candidates=[types.Candidate(
                finish_reason="STOP", content=types.Content(parts=[types.Part(text="speech")]))])
            with patch("scribeflow.engine.model_limits", return_value=RequestLimits(38_000_000, 37_000_000, 125, 0.98)), \
                 patch("scribeflow.gemini_transcribe.create_client") as create:
                generate = create.return_value.models.generate_content
                generate.return_value = response
                transcribe_file(source, root / "output", model=MODEL)
                manifest = json.loads((root / "output" / "manifest.json").read_text())
                chunks = manifest["chunks"]
                self.assertGreater(len(chunks), 1)
                self.assertEqual(generate.call_count, len(chunks))
                self.assertTrue(all(c["end"] - c["start"] <= 125 for c in chunks))
                self.assertEqual(chunks[0]["start"], 0)
                self.assertGreater(chunks[-1]["end"], 259)
                self.assertEqual(source.read_bytes(), original)

    def test_gemini_plain_uses_larger_limit_and_detail_remains_conservative(self):
        from google.genai import types
        from scribeflow.gemini_transcribe import MODEL
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".m4a", duration=130)
            size = source.stat().st_size
            response = types.GenerateContentResponse(candidates=[types.Candidate(
                finish_reason="STOP", content=types.Content(parts=[types.Part(
                    text="speech", audio_transcription=types.Transcription(
                        text="speech", speaker_label="spk_1"))]))])
            with patch("scribeflow.engine.model_limits", side_effect=lambda model="", detail="plain": model_limits(model, detail) if detail == "plain" else RequestLimits(size // 2, size // 3, 125, margin_seconds=5)), \
                 patch("scribeflow.gemini_transcribe.create_client") as create:
                generate = create.return_value.models.generate_content
                generate.return_value = response
                transcribe_file(source, root / "plain", model=MODEL)
                self.assertEqual(generate.call_count, 1)
                self.assertEqual(generate.call_args.kwargs["contents"][0].inline_data.data, source.read_bytes())
                generate.reset_mock()
                transcribe_file(source, root / "speakers", model=MODEL, detail="speakers")
                self.assertGreater(generate.call_count, 1)

    def test_gemini_confirmed_empty_splits_only_failed_range_and_reuses_children(self):
        from google.genai import types
        from scribeflow.gemini_transcribe import MODEL
        from scribeflow.pipeline import assemble_transcript, collect_run_metadata
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".m4a", duration=280)
            original = source.read_bytes()
            good = lambda text: types.GenerateContentResponse(candidates=[types.Candidate(
                finish_reason="STOP", content=types.Content(parts=[types.Part(text=text)]))])
            empty = types.GenerateContentResponse(candidates=[types.Candidate(finish_reason="STOP")])
            output = root / "output"
            with patch("scribeflow.engine.detect_silence_cut", return_value=None), \
                 patch("scribeflow.gemini_transcribe.create_client") as create:
                generate = create.return_value.models.generate_content
                generate.side_effect = [good("first"), empty, good("child one"), good("child two")]
                transcribe_file(source, output, model=MODEL, chunk_seconds=140, overlap_seconds=0)
                self.assertEqual(generate.call_count, 4)
                manifest = json.loads((output / "manifest.json").read_text())
                text, _ = assemble_transcript(output, manifest["chunks"])
                self.assertIn("[00:00:00–00:02:20]\nfirst", text)
                self.assertIn("[00:02:20–00:03:30]\nchild one", text)
                self.assertIn("child two", text)
                run = collect_run_metadata(output, manifest, output_format="txt", elapsed_seconds=1)
                self.assertEqual((run["api_request_count"], run["fallback_count"], run["planned_chunk_count"]), (4, 1, 2))
                self.assertEqual([(r["chunk"], r["outcome"], r["start_seconds"], r["end_seconds"]) for r in run["requests"]],
                                 [("0001", "completed", 0, 140), ("0002", "subdivided", 140, 280),
                                  ("0002-1", "completed", 140, 210), ("0002-2", "completed", 210, 280)])
                self.assertEqual(run["requests"][1]["fallback_reason"], "gemini_empty_response")
                transcribe_file(source, output, model=MODEL, chunk_seconds=140, overlap_seconds=0)
                self.assertEqual(generate.call_count, 4)
            self.assertEqual(source.read_bytes(), original)

    def test_uncertain_child_does_not_repeat_successful_parent_or_child(self):
        from google.genai import types
        from scribeflow.gemini_transcribe import MODEL
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".m4a", duration=12)
            limit = types.GenerateContentResponse(candidates=[types.Candidate(finish_reason="MAX_TOKENS")])
            good = types.GenerateContentResponse(candidates=[types.Candidate(
                finish_reason="STOP", content=types.Content(parts=[types.Part(text="speech")]))])
            output = root / "output"
            with patch("scribeflow.gemini_transcribe.create_client") as create:
                generate = create.return_value.models.generate_content
                generate.side_effect = [limit, good, TimeoutError("ambiguous response")]
                with self.assertRaises(TimeoutError):
                    transcribe_file(source, output, model=MODEL, overlap_seconds=0)
                self.assertTrue((output / "transcripts" / "0001-1.json").exists())
                with self.assertRaisesRegex(RuntimeError, "uncertain"):
                    transcribe_file(source, output, model=MODEL, overlap_seconds=0)
                self.assertEqual(generate.call_count, 3)
                self.assertFalse((output / "transcripts" / "0001.json").exists())

    def test_split_budget_stops_at_original_duration_and_policy_errors_never_split(self):
        from google.genai import types
        from scribeflow.gemini_transcribe import MODEL, GeminiTranscriptionError
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".m4a", duration=12)
            for reason, expected in (("MAX_TOKENS", 2), ("SAFETY", 1)):
                with self.subTest(reason=reason), patch("scribeflow.gemini_transcribe.create_client") as create:
                    generate = create.return_value.models.generate_content
                    generate.return_value = types.GenerateContentResponse(candidates=[types.Candidate(finish_reason=reason)])
                    with self.assertRaises(GeminiTranscriptionError):
                        transcribe_file(source, root / reason, model=MODEL, overlap_seconds=0)
                    self.assertEqual(generate.call_count, expected)

    def test_openai_payload_rejection_splits_but_refusal_stops_and_can_be_sent_again(self):
        import httpx2 as httpx
        from openai import APIStatusError
        from scribeflow.models import ProviderRefused
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".m4a", duration=12)
            for status, expected in ((413, 3), (401, 1)):
                with self.subTest(status=status), \
                     patch("scribeflow.openai_transcribe.get_api_key", return_value="test"), \
                     patch("openai.OpenAI") as client:
                    create = client.return_value.audio.transcriptions.create
                    exc = APIStatusError("provider response", response=httpx.Response(
                        status, request=httpx.Request("POST", "https://example.invalid")), body={})
                    create.side_effect = [exc, SimpleNamespace(text="one"), SimpleNamespace(text="two")]
                    if status == 413:
                        transcribe_file(source, root / str(status), overlap_seconds=0)
                    else:
                        with self.assertRaises(ProviderRefused):
                            transcribe_file(source, root / str(status), overlap_seconds=0)
                    self.assertEqual(create.call_count, expected)
                    if status == 401:  # not left as an uncertain paid request
                        transcribe_file(source, root / str(status), overlap_seconds=0)

    def test_provider_refusals_are_distinguished_from_ambiguous_failures(self):
        import httpx2 as httpx
        from google.genai.errors import ClientError, ServerError
        from openai import APIStatusError, APITimeoutError
        from scribeflow import gemini_transcribe, openai_transcribe
        request = httpx.Request("POST", "https://example.invalid")
        for status, code, kind, expected in (
                (429, "credit_balance_exhausted", "insufficient_quota", "credits_exhausted"),
                (429, "project_spend_limit_exceeded", "insufficient_quota", "spend_limit"),
                (429, "insufficient_quota", "insufficient_quota", "spend_limit"),
                (429, "rate_limit_exceeded", "requests", "rate_limited"),
                (401, "invalid_api_key", "invalid_request_error", "access_denied"),
                (400, None, "invalid_request_error", None), (500, None, "server_error", None)):
            with self.subTest(status=status, code=code):
                exc = APIStatusError("x", response=httpx.Response(status, request=request), body={"code": code, "type": kind})
                self.assertEqual(openai_transcribe.refusal_reason(exc), expected)
        self.assertIsNone(openai_transcribe.refusal_reason(APITimeoutError(request=request)))
        self.assertEqual(gemini_transcribe.refusal_reason(ClientError(429, {})), "rate_limited")
        self.assertEqual(gemini_transcribe.refusal_reason(ClientError(403, {})), "access_denied")
        self.assertIsNone(gemini_transcribe.refusal_reason(ClientError(400, {})))
        self.assertIsNone(gemini_transcribe.refusal_reason(ServerError(503, {})))

    def test_auto_language_omits_api_language_hint(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".mp3", duration=3)
            payloads = []
            def create(*, file, **payload):
                payloads.append(payload)
                return SimpleNamespace(text="hello")
            client = SimpleNamespace(
                audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create))
            )
            with patch("scribeflow.openai_transcribe.get_api_key", return_value="test"), \
                 patch("openai.OpenAI", return_value=client):
                transcribe_file(source, root / "auto")
                transcribe_file(source, root / "korean", language="ko")
            self.assertEqual(payloads, [
                {"model": "gpt-transcribe"},
                {"model": "gpt-transcribe", "languages": ["ko"]},
            ])

    def test_multitrack_split_rejects_without_dropping_second_track(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "two-tracks.mp4"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=3",
                "-map", "0:a", "-map", "1:a",
                "-c:a", "aac", str(source),
            ], check=True, capture_output=True)
            with patch("scribeflow.openai_transcribe.get_api_key", return_value="test"), \
                 patch("scribeflow.engine.model_limits", return_value=RequestLimits(1, 1)):
                with self.assertRaisesRegex(ValueError, "다중 오디오 트랙"):
                    transcribe_file(source, root / "output")
            self.assertFalse((root / "output").exists())

    def test_large_mp3_and_m4a_use_copy_only_and_fit_byte_limit(self):
        for suffix in (".mp3", ".m4a"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                source = self.make_audio(root, suffix)
                original = source.read_bytes()
                captured = []
                with patch("scribeflow.engine.model_limits", return_value=RequestLimits(80_000, 70_000)):
                    with patch("scribeflow.openai_transcribe.get_api_key", return_value="test"):
                        with patch("openai.OpenAI", return_value=self.fake_client(captured)):
                            transcribe_file(source, root / "output", retain_chunks=(suffix == ".mp3"))
                self.assertGreater(len(captured), 1)
                self.assertEqual(source.read_bytes(), original)
                self.assertTrue(all(ext == suffix for ext, _ in captured))
                self.assertTrue(all(0 < len(blob) <= 70_000 for _, blob in captured))
                manifest = json.loads((root / "output" / "manifest.json").read_text())
                self.assertEqual(manifest["encoding"], "stream-copy")
                self.assertEqual(len(manifest["chunks"]), len(captured))
                self.assertTrue(all(
                    chunk["end"] > chunk["start"] for chunk in manifest["chunks"]
                ))

    def test_lossless_split_preserves_every_encoded_packet(self):
        """Boundary seeks must neither repeat nor lose encoded audio packets."""
        formats = (
            (".mp3", "libmp3lame"), (".m4a", "aac"),
            (".ogg", "libopus"), (".webm", "libopus"),
        )

        def packet_hashes(path: Path) -> list[str]:
            result = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-select_streams", "a:0",
                    "-show_packets", "-show_data_hash", "sha256",
                    "-show_entries", "packet=data_hash", "-of", "json", str(path),
                ],
                check=True, capture_output=True, text=True,
            )
            return [
                packet["data_hash"]
                for packet in json.loads(result.stdout)["packets"]
            ]

        for suffix, codec in formats:
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                source = root / ("noise" + suffix)
                subprocess.run(
                    [
                        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i",
                        "anoisesrc=c=pink:sample_rate=48000:duration=12",
                        "-c:a", codec, str(source),
                    ],
                    check=True, capture_output=True, text=True,
                )
                original_bytes = source.read_bytes()
                original_packets = packet_hashes(source)
                chunks = prepare_stream_copy_chunks(
                    source, 12.0, 4, 0, root / "chunks",
                )
                self.assertEqual(len(chunks), 3)
                actual_packets = [
                    packet
                    for chunk in chunks
                    for packet in packet_hashes(
                        root / "chunks" / f"{chunk.name}{suffix}"
                    )
                ]
                self.assertEqual(actual_packets, original_packets)
                self.assertEqual(source.read_bytes(), original_bytes)

    def test_interrupted_preflight_staging_is_resumable(self):
        """A failure after manifest creation must not force a paid restart."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = self.make_audio(root, ".mp3")
            original = source.read_bytes()
            output = root / "output"
            captured = []
            client = self.fake_client(captured)
            with patch("scribeflow.engine.model_limits", return_value=RequestLimits(80_000, 70_000)):
                with patch("scribeflow.openai_transcribe.get_api_key", return_value="test"):
                    with patch("openai.OpenAI", return_value=client):
                        with patch(
                            "scribeflow.engine.publish_prepared_chunk",
                            side_effect=OSError("simulated interrupted copy"),
                        ):
                            with self.assertRaisesRegex(OSError, "interrupted"):
                                transcribe_file(source, output)
                        self.assertTrue((output / "manifest.json").is_file())
                        self.assertEqual(captured, [])
                        transcribe_file(source, output)
            self.assertGreater(len(captured), 1)
            self.assertEqual(source.read_bytes(), original)
            self.assertTrue(all(
                0 < len(payload) <= 70_000 for _, payload in captured
            ))

    def test_cross_filesystem_publish_uses_atomic_copy_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "validated.mp3"
            destination = root / "published.mp3"
            source.write_bytes(b"validated encoded audio")
            original_replace = Path.replace
            injected = {"raised": False}

            def fail_rename_once(path, target):
                if path == source and not injected["raised"]:
                    injected["raised"] = True
                    raise OSError(errno.EXDEV, "cross-filesystem rename")
                return original_replace(path, target)

            with patch.object(Path, "replace", fail_rename_once):
                publish_prepared_chunk(source, destination)

            self.assertTrue(injected["raised"])
            self.assertEqual(destination.read_bytes(), b"validated encoded audio")
            self.assertFalse((root / "published.mp3.part").exists())

    def test_unsupported_audio_is_not_lossily_converted(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "recording.wma"
            source.write_bytes(b"not audio")
            with patch("scribeflow.openai_transcribe.get_api_key", return_value="test"):
                with patch("scribeflow.engine.inspect_audio", return_value={
                    "size_bytes": 42, "duration_seconds": 10,
                }):
                    with self.assertRaisesRegex(ValueError, "지원하지 않는 파일 형식"):
                        transcribe_file(source, Path(folder) / "output")


if __name__ == "__main__":
    unittest.main()
