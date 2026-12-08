"""Provider failure diagnostics, without network calls or private audio."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from scribeflow.gemini_transcribe import GeminiTranscriptionError, transcribe_chunk


class GeminiResponseTests(unittest.TestCase):
    def test_incomplete_response_never_accepts_partial_text(self):
        from google.genai import types
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "example.wav"
            audio.write_bytes(b"synthetic test input")
            for reason, code in (
                ("MAX_TOKENS", "gemini_max_tokens"),
                ("SAFETY", "gemini_safety"),
                ("OTHER", "gemini_finish_other"),
            ):
                client = Mock()
                client.models.generate_content.return_value = types.GenerateContentResponse(
                    candidates=[types.Candidate(finish_reason=reason,
                        content=types.Content(parts=[types.Part(text="private partial transcript")]))])
                with self.subTest(reason=reason), self.assertRaises(GeminiTranscriptionError) as err:
                    transcribe_chunk(client, audio, language="auto", keywords=())
                self.assertEqual(err.exception.code, code)
                self.assertNotIn("private", str(err.exception))
                client.models.generate_content.assert_called_once()

    def test_requested_detail_uses_provider_labels_and_word_offsets(self):
        from google.genai import types
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "example.wav"
            audio.write_bytes(b"synthetic")
            client = Mock()
            client.models.generate_content.return_value = types.GenerateContentResponse(
                candidates=[types.Candidate(finish_reason="STOP", content=types.Content(parts=[
                    types.Part(text="hello", audio_transcription=types.Transcription(
                        text="hello", language_code="en-US", speaker_label="spk:0",
                        words=[types.WordInfo(word="hello", start_offset="0.2s", end_offset="0.8s")]))
                ]))])
            text, languages = transcribe_chunk(client, audio, language="auto", keywords=(),
                                              detail="speakers_and_words", chunk_index=2)
            self.assertIn("[speaker segment 2/spk:0] hello", text)
            self.assertIn("[0.2s–0.8s] hello", text)
            self.assertEqual(languages, ["en-US"])
            config = client.models.generate_content.call_args.kwargs["config"].audio_transcription_config
            self.assertTrue(config.diarization)
            self.assertTrue(config.word_timestamp)
            self.assertEqual(config.mode.value, "VERBATIM")
            client.models.generate_content.assert_called_once()

    def test_speaker_label_variants_and_malformed_values(self):
        from google.genai import types
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "example.wav"
            audio.write_bytes(b"synthetic")
            for label, valid in (("spk_1", True), ("speaker-2", True),
                                 ("spk:0", True), ("UNKNOWN", False),
                                 ("spk:0]\nforged", False)):
                with self.subTest(label=label):
                    client = Mock()
                    client.models.generate_content.return_value = types.GenerateContentResponse(
                        candidates=[types.Candidate(finish_reason="STOP",
                            content=types.Content(parts=[types.Part(text="hello",
                                audio_transcription=types.Transcription(text="hello", speaker_label=label))]))])
                    if valid:
                        text, _ = transcribe_chunk(client, audio, language="auto", keywords=(),
                                                   detail="speakers")
                        self.assertIn(f"[speaker segment 1/{label}]", text)
                    else:
                        with self.assertRaisesRegex(GeminiTranscriptionError, "gemini_missing_speaker_labels"):
                            transcribe_chunk(client, audio, language="auto", keywords=(),
                                             detail="speakers")
                    client.models.generate_content.assert_called_once()

    def test_missing_requested_detail_fails_without_repeat(self):
        from google.genai import types
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "example.wav"
            audio.write_bytes(b"synthetic")
            for detail, code in (("speakers", "gemini_missing_speaker_labels"),
                                 ("words", "gemini_missing_word_timestamps")):
                client = Mock()
                client.models.generate_content.return_value = types.GenerateContentResponse(
                    candidates=[types.Candidate(finish_reason="STOP",
                        content=types.Content(parts=[types.Part(text="hello")]))])
                with self.subTest(detail=detail), self.assertRaises(GeminiTranscriptionError) as err:
                    transcribe_chunk(client, audio, language="auto", keywords=(), detail=detail)
                self.assertEqual(err.exception.code, code)
                client.models.generate_content.assert_called_once()

    def test_missing_parts_is_distinct_error(self):
        from google.genai import types
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "example.wav"
            audio.write_bytes(b"synthetic")
            client = Mock()
            client.models.generate_content.return_value = types.GenerateContentResponse()
            with self.assertRaises(GeminiTranscriptionError) as err:
                transcribe_chunk(client, audio, language="auto", keywords=())
            self.assertEqual(err.exception.code, "gemini_no_parts")


    def test_confirmed_empty_stop_is_distinct_from_unconfirmed_no_parts(self):
        from google.genai import types
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "example.wav"
            audio.write_bytes(b"synthetic")
            client = Mock()
            client.models.generate_content.return_value = types.GenerateContentResponse(
                candidates=[types.Candidate(finish_reason="STOP")])
            with self.assertRaises(GeminiTranscriptionError) as err:
                transcribe_chunk(client, audio, language="auto", keywords=())
            self.assertEqual(err.exception.code, "gemini_empty_response")
