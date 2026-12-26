"""Google managed, prerecorded speech transcription; no Drive credentials."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .provenance import provider_observations

from .models import GEMINI_MODEL as MODEL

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


def is_configured() -> bool:
    from importlib.util import find_spec
    return (bool(os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip())
            and find_spec("google") is not None and find_spec("google.genai") is not None)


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
                     model: str = MODEL, prompt: str = "", detail: str = "plain", chunk_index: int = 1,
                     observations: dict | None = None):
    from google.genai import types

    from .cloud_run import normalize_transcription_model, normalize_transcription_detail
    normalize_transcription_model(model, prompt, keywords=keywords, language=language)
    normalize_transcription_detail(model, detail)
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
        model=model,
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


def refusal_reason(exc: Exception) -> str | None:
    """Google does not report exhausted credits separately from its other limits."""
    from google.genai.errors import ClientError
    if not isinstance(exc, ClientError):
        return None
    return {429: "rate_limited", 401: "access_denied", 402: "access_denied", 403: "access_denied"}.get(exc.code)


def confirmed_split_reason(exc: Exception, duration: float) -> str | None:
    if isinstance(exc, GeminiTranscriptionError):
        if exc.code in ("gemini_max_tokens", "gemini_continuation_required") or (
                exc.code == "gemini_empty_response" and duration > 120):
            return exc.code
        return None
    from google.genai.errors import ClientError
    return "http_413" if isinstance(exc, ClientError) and exc.code == 413 else None
