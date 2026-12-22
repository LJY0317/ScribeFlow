"""Take only the sound out of a video before any size, split or upload decision."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Containers the transcription providers do not accept, even without a picture.
VIDEO_SUFFIXES = frozenset({".mov", ".m4v", ".mkv", ".avi", ".3gp"})
# Accepted containers that can also hold a picture.
_MIXED_SUFFIXES = frozenset({".mp4", ".mpeg", ".webm"})
# Copied without re-encoding into a container the providers accept.
_COPY_SUFFIX = {"aac": ".m4a", "mp3": ".mp3", "opus": ".webm", "vorbis": ".webm", "flac": ".flac"}
# Uncompressed sound becomes lossless FLAC; only the remaining codecs need AAC.
_LOSSLESS_PREFIXES = ("pcm_", "alac")
# Phones store an extra spatial track beside the ordinary one; FFmpeg cannot decode it.
_UNDECODABLE = frozenset({None, "none", "unknown", "apac"})


class MediaError(ValueError):
    """A recording that must stop before any paid request."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Origin:
    """Identity of the user's file when the engine receives only its sound."""

    sha256: str
    size_bytes: int
    extraction: str


def extract_audio(source: Path, directory: Path) -> tuple[Path, str] | None:
    """Return a sound-only copy and how it was made, or None for ordinary audio."""
    suffix = source.suffix.lower()
    if suffix not in VIDEO_SUFFIXES | _MIXED_SUFFIXES:
        return None
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)],
            capture_output=True, text=True, check=True)
        streams = json.loads(probe.stdout).get("streams", [])
    except (subprocess.CalledProcessError, ValueError):
        raise MediaError("unreadable_media", "파일을 읽을 수 없습니다. 손상되었거나 지원하지 않는 형식입니다.") from None
    picture = any(s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
                  for s in streams)
    if not picture and suffix not in VIDEO_SUFFIXES:
        return None
    tracks = [s for s in streams if s.get("codec_type") == "audio" and s.get("codec_name") not in _UNDECODABLE]
    if not tracks:
        raise MediaError("no_audio_track", "이 파일에는 전사할 수 있는 소리가 없습니다.")
    if len(tracks) > 1:
        raise MediaError("multiple_audio_tracks",
                         "음성 트랙이 여러 개입니다. 일부 대화가 빠지지 않도록 중단했습니다. 한 트랙만 담아 다시 시도하세요.")
    track = tracks[0]
    if copied := _COPY_SUFFIX.get(track["codec_name"]):
        suffix, codec, method = copied, ["-c:a", "copy"], "stream-copy"
    elif track["codec_name"].startswith(_LOSSLESS_PREFIXES):
        suffix, codec, method = ".flac", ["-c:a", "flac"], "flac"
    else:
        channels = str(min(2, int(track.get("channels") or 1)))
        suffix, codec, method = ".m4a", ["-c:a", "aac", "-b:a", "128k", "-ac", channels], "aac-128k"
    target = directory / ("sound" + suffix)
    try:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-n", "-i", str(source),
             "-map", f"0:{track['index']}", "-vn", "-sn", "-dn", "-map_metadata", "-1", *codec, str(target)],
            capture_output=True, text=True, check=True)
    except BaseException as exc:
        target.unlink(missing_ok=True)
        if isinstance(exc, subprocess.CalledProcessError):
            raise MediaError("audio_extraction_failed", "영상에서 음성을 꺼내지 못했습니다.") from None
        raise
    return target, method
