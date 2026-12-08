"""Google managed, prerecorded speech transcription; no Drive credentials."""

from __future__ import annotations

import os
from pathlib import Path

MODEL = "gemini-3.5-transcribe"
MAX_SECONDS = 900
MIME_TYPES = {
    ".flac": "audio/flac", ".mp3": "audio/mp3", ".mp4": "audio/mp4",
    ".mpeg": "audio/mpeg", ".mpga": "audio/mpga", ".m4a": "audio/m4a",
    ".ogg": "audio/ogg", ".wav": "audio/wav", ".webm": "audio/webm",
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


def transcribe_chunk(client, audio: Path, *, language: str, keywords: tuple[str, ...]):
    from google.genai import types

    config = {"mode": "VERBATIM"}
    if language != "auto":
        config["language_codes"] = [language]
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
    for candidate in response.candidates or []:
        reason = getattr(candidate.finish_reason, "value", candidate.finish_reason)
        if reason and reason != "STOP":
            raise RuntimeError("Gemini transcription did not complete normally")
    texts, languages = [], []
    for part in response.parts or []:
        transcription = part.audio_transcription
        text = part.text or (transcription.text if transcription else None)
        if text:
            texts.append(text)
        if transcription and transcription.language_code:
            languages.append(transcription.language_code)
    if not texts and not response.parts:
        raise RuntimeError("Gemini returned no transcription parts")
    return "\n".join(texts), languages
