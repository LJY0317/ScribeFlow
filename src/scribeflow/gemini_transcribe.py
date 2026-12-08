"""Google managed, prerecorded speech transcription; no Drive credentials."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .provenance import provider_observations

MODEL = "gemini-3.5-transcribe"
# Application limits, not guaranteed provider limits. A 26m07s/38.33 MB
# plain request passed; 44m45s returned STOP with no parts.
MAX_SECONDS = 1500
MAX_BYTES = 38_000_000
TARGET_BYTES = 37_000_000
DETAIL_MAX_SECONDS = 125
MIME_TYPES = {
    ".flac": "audio/flac", ".mp3": "audio/mp3", ".mp4": "audio/mp4",
    ".mpeg": "audio/mpeg", ".mpga": "audio/mpga", ".m4a": "audio/m4a",
    ".ogg": "audio/ogg", ".wav": "audio/wav", ".webm": "audio/webm",
}


class GeminiTranscriptionError(RuntimeError):
    """Safe provider error code; never retain transcript text or API messages."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# Provider enum values only; unknown responses must not leak raw data.
_FINISH_CODES = {
    "MAX_TOKENS": "gemini_max_tokens",
    "CONTINUATION": "gemini_continuation_required",
    "SAFETY": "gemini_safety",
    "RECITATION": "gemini_recitation",
    "SPII": "gemini_spii",
    "PROHIBITED_CONTENT": "gemini_prohibited_content",
    "OTHER": "gemini_finish_other",
    "FINISH_REASON_UNSPECIFIED": "gemini_finish_unspecified",
}


def create_client():
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise RuntimeError("Gemini requires Python 3.11+ and the scribeflow[gemini] extra") from exc

    project = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if not project:
        raise ValueError("Set GOOGLE_CLOUD_PROJECT for Gemini transcription")
    return genai.Client(
        enterprise=True, project=project, location="global",
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def transcribe_chunk(client, audio: Path, *, language: str, keywords: tuple[str, ...],
                     detail: str = "plain", chunk_index: int = 1,
                     observations: dict | None = None):
    from google.genai import types

    from .cloud_run import normalize_transcription_detail
    normalize_transcription_detail(MODEL, detail)
    speakers = detail in ("speakers", "speakers_and_words")
    words = detail in ("words", "speakers_and_words")
    config = {"mode": "VERBATIM"}
    if speakers:
        config["diarization"] = True
    if words:
        config["word_timestamp"] = True
    if language != "auto":
        # ScribeFlow uses lowercase ISO hints; Gemini expects BCP-47.
        config["language_codes"] = [{"ko": "ko-KR", "en": "en-US",
                                     "ja": "ja-JP", "zh-cn": "cmn-Hans-CN",
                                     "zh-hk": "yue-Hant-HK"}.get(language, language)]
    if keywords:
        config["custom_vocabulary"] = list(keywords)
    response = client.models.generate_content(
        model=MODEL,
        contents=[types.Part.from_bytes(
            data=audio.read_bytes(), mime_type=MIME_TYPES[audio.suffix.lower()],
        )],
        config=types.GenerateContentConfig(
            audio_transcription_config=types.AudioTranscriptionConfig(**config),
        ),
    )
    if observations is not None:
        observations.update(provider_observations(response, gemini=True))
    for candidate in response.candidates or []:
        reason = getattr(candidate.finish_reason, "value", candidate.finish_reason)
        if reason and reason != "STOP":
            raise GeminiTranscriptionError(_FINISH_CODES.get(reason, "gemini_finish_unknown"))
    texts, languages, has_speaker = [], [], False
    for part in response.parts or []:
        transcription = part.audio_transcription
        text = part.text or (transcription.text if transcription else None)
        if text and text.strip():
            if speakers:
                label = transcription.speaker_label if transcription else None
                # Gemini returns segment-local labels such as spk:0.
                # Accept safe identifier separators, not formatting/control text.
                known = (isinstance(label, str)
                         and bool(re.fullmatch(r"[A-Za-z0-9_:-]{1,64}", label))
                         and label.upper() != "UNKNOWN")
                has_speaker = has_speaker or known
                text = f"[speaker segment {chunk_index}/{label if known else 'unknown'}] {text}"
            if words:
                items = transcription.words if transcription else None
                if not items:
                    raise GeminiTranscriptionError("gemini_missing_word_timestamps")
                timing = []
                for word in items:
                    a, b = word.start_offset, word.end_offset
                    if not (isinstance(a, str) and isinstance(b, str)
                            and re.fullmatch(r"\d+(?:\.\d+)?s", a)
                            and re.fullmatch(r"\d+(?:\.\d+)?s", b)
                            and float(a[:-1]) <= float(b[:-1])
                            and isinstance(word.word, str) and word.word.strip()):
                        raise GeminiTranscriptionError("gemini_invalid_word_timestamp")
                    timing.append(f"[{a}–{b}] {word.word}")
                text += "\n[Word times relative to this audio segment]\n" + "\n".join(timing)
            texts.append(text)
        if transcription and transcription.language_code:
            languages.append(transcription.language_code)
    if speakers and texts and not has_speaker:
        raise GeminiTranscriptionError("gemini_missing_speaker_labels")
    if not texts and not response.parts:
        feedback = response.prompt_feedback
        if feedback and feedback.block_reason:
            raise GeminiTranscriptionError("gemini_prompt_blocked")
        # An explicit completed response with no parts is different from an
        # unconfirmed/malformed response. Only the former may be subdivided.
        if response.candidates and all(
            getattr(c.finish_reason, "value", c.finish_reason) == "STOP"
            for c in response.candidates
        ):
            raise GeminiTranscriptionError("gemini_empty_response")
        raise GeminiTranscriptionError("gemini_no_parts")
    return "\n".join(texts), languages
