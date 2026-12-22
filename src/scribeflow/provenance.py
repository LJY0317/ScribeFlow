"""Provenance and the shared model-upgrade policy for final transcripts."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import __version__
from .models import MODELS

_FOOTER = re.compile(
    r"^(?:<!-- ScribeFlow Metadata: (?P<metadata>[^\r\n]*) -->\s*\n)?"
    r"<!-- ScribeFlow SHA256: (?P<sha256>[0-9a-f]{64}) -->[ \t]*\r?$",
    re.MULTILINE,
)
_MODEL_DETAILS = re.compile(
    r" \| Provider: (?P<provider>[^|]+) \| Model ID: (?P<model_id>[\w.:-]+)"
    r" \| Snapshot: (?P<snapshot>[^|]+) \| Transcribed at: (?P<transcribed_at>[^|]+)"
    r" \| ScribeFlow version: (?P<scribeflow_version>[^|]+)\Z"
)


_BODY_DIGEST = re.compile(r" \| Transcript SHA256: ([0-9a-f]{64})(?= \|)")


def _footer(transcript: str) -> re.Match | None:
    """The last footer identifies the transcript; notes may follow it."""
    match = None
    for match in _FOOTER.finditer(transcript):
        pass
    return match


def _body(transcript: str, footer: re.Match) -> str:
    # Notes after the footer belong to the body, so they count as a manual edit.
    return transcript[:footer.start()] + transcript[footer.end():].strip()


def _body_sha256(body: str) -> str:
    # Native Windows newline translation must not count as a manual edit.
    return hashlib.sha256(body.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def model_upgrade_recommended(details: dict | None, current_model: str) -> bool:
    """Only explicitly supported upgrade pairs qualify; unknown models are kept."""
    spec = MODELS.get(current_model)
    return bool(
        spec and details and details.get("provider") == spec.provider
        and details.get("model_id") in spec.upgrades_from
    )


def can_upgrade_transcript(transcript: str, current_model: str) -> bool:
    """Called only after matching the original audio SHA-256.

    A recorded, matching body hash is required. Older transcripts or manually
    edited bodies can only be replaced by an explicit retranscription.
    """
    if not model_upgrade_recommended(transcript_model(transcript), current_model):
        return False
    footer = _footer(transcript)
    digest = _BODY_DIGEST.search(footer["metadata"] or "")
    return bool(digest and digest[1] == _body_sha256(_body(transcript, footer)))


@dataclass(frozen=True)
class TranscriptMetadata:
    source_filename: str
    source_size_bytes: int
    duration_seconds: float
    provider: str
    model_id: str
    completed_at: datetime
    snapshot: str | None = None
    detected_languages: tuple[str, ...] = ()
    detail: str = "plain"
    run: dict | None = None


def source_fingerprint(transcript: str) -> str | None:
    """Return the source SHA-256 recorded in the transcript footer."""
    match = _footer(transcript)
    return match["sha256"] if match else None


def transcript_model(transcript: str) -> dict | None:
    """Read recorded model details from current TXT; legacy SHA-only TXT has none."""
    footer = _footer(transcript)
    model = _MODEL_DETAILS.search(footer["metadata"] or "") if footer else None
    if model is None:
        return None
    details = model.groupdict()
    if details["snapshot"] == "미공개":
        details["snapshot"] = None
    return details


def transcript_source_name(transcript: str) -> str | None:
    """Read the recorded file name; SHA-only transcripts have none."""
    footer = _footer(transcript)
    match = re.search(r"Source: (\"(?:[^\"\\]|\\.)*\") \|", footer["metadata"] or "") if footer else None
    return json.loads(match[1]) if match else None


def transcript_detail(transcript: str) -> str:
    footer = _footer(transcript)
    match = re.search(r" \| Transcript SHA256: [0-9a-f]{64} \| Detail: (speakers_and_words|speakers|words)(?= \| Provider:)", footer["metadata"] or "") if footer else None
    return match[1] if match else "plain"


def transcript_run(transcript: str) -> dict | None:
    """Read the versioned run metadata; legacy settings remain unknown."""
    footer = _footer(transcript)
    if not footer:
        return None
    match = re.search(r" \| Run: (\{[^|]*\}) \| Transcript SHA256:",
                      footer["metadata"] or "")
    if not match:
        return None
    try:
        data = json.loads(match[1])
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("schema") == 1 else None


def _footer_json(value) -> str:
    # Prevent arbitrary filenames, keywords and prompts from creating a
    # second footer field, terminating an HTML comment, or adding a line.
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            .replace("|", r"\u007c").replace("<", r"\u003c").replace(">", r"\u003e")
            .replace(chr(0x2028), r"\u2028").replace(chr(0x2029), r"\u2029"))


def _safe_identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", value) else None


def build_revision() -> str | None:
    # The tested container build supplies its public source revision. Do not
    # guess a checkout revision for editable or locally installed packages.
    value = os.environ.get("SCRIBEFLOW_BUILD_REVISION", "")
    return value if re.fullmatch(r"[0-9a-f]{40,64}", value) else None


def provider_observations(response, *, gemini: bool) -> dict:
    """Keep only actual provider identifiers and numeric usage, never raw responses."""
    result = {}
    request_id = _safe_identifier(getattr(response, "response_id" if gemini else "_request_id", None))
    if request_id:
        result["response_id" if gemini else "request_id"] = request_id
    if gemini:
        version = _safe_identifier(getattr(response, "model_version", None))
        if version:
            result["model_version"] = version
    usage = getattr(response, "usage_metadata" if gemini else "usage", None)
    fields = (("prompt_token_count", "candidates_token_count", "total_token_count",
               "cached_content_token_count", "thoughts_token_count", "tool_use_prompt_token_count")
              if gemini else ("input_tokens", "output_tokens", "total_tokens", "seconds"))
    def numbers(obj, names):
        return {name: value for name in names
                if type(value := getattr(obj, name, None)) in (int, float)
                and math.isfinite(value) and value >= 0}
    actual_usage = numbers(usage, fields)
    if not gemini:
        details = numbers(getattr(usage, "input_token_details", None), ("audio_tokens", "text_tokens"))
        if details:
            actual_usage["input_token_details"] = details
    if actual_usage:
        result["usage"] = actual_usage
    return result


def strip_transcript_footer(transcript: str) -> str:
    """Remove the current or legacy footer for speech-only comparisons."""
    footer = _footer(transcript)
    return _body(transcript, footer) if footer else transcript


def stamp_transcript(
    transcript: str, sha256: str, metadata: TranscriptMetadata | None = None,
) -> str:
    """Append provenance while retaining the legacy checksum on the last line."""
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError("원본 오디오 SHA-256 값이 올바르지 않습니다.")
    existing = source_fingerprint(transcript)
    if existing:
        if existing != sha256:
            raise ValueError("다른 원본의 SHA-256이 이미 기록되어 있습니다.")
        return transcript
    separator = "\n" if transcript.endswith("\n") else "\n\n"
    footer = f"<!-- ScribeFlow SHA256: {sha256} -->\n"
    if metadata is not None:
        filename = _footer_json(metadata.source_filename)
        duration = timedelta(milliseconds=round(metadata.duration_seconds * 1000))
        completed_at = metadata.completed_at.isoformat(timespec="seconds")
        detected_languages = ", ".join(metadata.detected_languages) or "확인 불가"
        details = (
            f"<!-- ScribeFlow Metadata: Source: {filename} | Duration: {duration}"
            f" | Size: {metadata.source_size_bytes:,} bytes"
            f" | Detected languages: {detected_languages}"
            + (f" | Run: {_footer_json(metadata.run)}" if metadata.run is not None else "")
            + f" | Transcript SHA256: {_body_sha256(transcript + separator)}"
            + (f" | Detail: {metadata.detail}" if metadata.detail != "plain" else "")
            + f" | Provider: {metadata.provider} | Model ID: {metadata.model_id}"
            f" | Snapshot: {metadata.snapshot or '미공개'} | Transcribed at: {completed_at}"
            f" | ScribeFlow version: {__version__} -->\n"
        )
        footer = details + footer
    return transcript + separator + footer
