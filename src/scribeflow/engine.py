"""Audio inspection, chunk creation, incremental transcription and export."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import tempfile
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from . import gemini_transcribe, openai_transcribe
from .cloud_run import normalize_transcription_model, normalize_transcription_detail
from .models import MODELS, ProviderRefused, configured_model, model_spec, model_limits
from .media import VIDEO_SUFFIXES, Origin
from .provenance import build_revision
from . import __version__

SUPPORTED_SUFFIXES = frozenset({
    ".flac", ".mp3", ".mp4", ".mpeg", ".mpga", ".m4a", ".ogg", ".wav", ".webm",
}) | VIDEO_SUFFIXES


def auto_chunk_seconds(
    duration: float, size_bytes: int, *, max_bytes: int | None = None,
    target_bytes: int | None = None, headroom: float = 0.85,
) -> int:
    """Estimate a copy-only chunk length; actual bytes are checked before upload."""
    limits = model_limits()
    max_bytes = limits.max_bytes if max_bytes is None else max_bytes
    target_bytes = limits.target_bytes if target_bytes is None else target_bytes
    if size_bytes <= max_bytes:
        return max(1, int(duration) + 1)
    return max(1, int(duration * target_bytes / size_bytes * headroom))


# Static adapters; no plugin loader or provider discovery at runtime.
_ADAPTERS = {"OpenAI": openai_transcribe, "Google": gemini_transcribe}


def alternative_model(refused: list[ProviderRefused], detail: str) -> str | None:
    """A configured model of a provider that has not refused, able to produce the same detail."""
    tried = {item.provider for item in refused}
    return next((model for model, spec in MODELS.items() if spec.provider not in tried
                 and detail in spec.details and _ADAPTERS[spec.provider].is_configured()), None)


MAX_FALLBACK_DEPTH = 2


@dataclass(frozen=True)
class Chunk:
    index: int
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def name(self) -> str:
        return f"{self.index:04d}"

    def as_dict(self) -> dict:
        return {"index": self.index, "start": self.start, "end": self.end}


def require_audio_tools() -> None:
    missing = [name for name in ("ffmpeg", "ffprobe") if not shutil.which(name)]
    if missing:
        raise RuntimeError("필수 프로그램이 없습니다: " + ", ".join(missing))


def inspect_audio(source: Path) -> dict:
    """Get duration and first audio codec without modifying the source."""
    source = source.expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError("입력 경로가 파일이 아닙니다.")
    require_audio_tools()
    process = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_format", "-show_streams",
            "-of", "json", str(source),
        ],
        capture_output=True, text=True, check=True,
    )
    result = json.loads(process.stdout)
    audio_streams = [
        stream for stream in result.get("streams", [])
        if stream.get("codec_type") == "audio"
    ]
    if not audio_streams:
        raise ValueError("오디오 트랙을 찾지 못했습니다.")
    duration_text = result.get("format", {}).get("duration")
    if not duration_text:
        duration_text = audio_streams[0].get("duration")
    if not duration_text:
        raise ValueError("녹음 길이를 확인하지 못했습니다.")
    duration = float(duration_text)
    if not (0 < duration < float("inf")):
        raise ValueError("잘못된 오디오 길이입니다.")
    return {
        "duration_seconds": duration,
        "codec": audio_streams[0].get("codec_name", "unknown"),
        "audio_tracks": len(audio_streams),
        "size_bytes": source.stat().st_size,
    }


def plan_chunks(
    duration: float, chunk_seconds: int = 600, overlap_seconds: int = 3,
) -> list[Chunk]:
    if not (duration > 0):
        raise ValueError("녹음 길이는 0보다 커야 합니다.")
    if chunk_seconds < 1:
        raise ValueError("구간 길이는 최소 1초입니다.")
    if not (0 <= overlap_seconds < chunk_seconds / 4):
        raise ValueError("겹침은 구간 길이의 1/4 미만이어야 합니다.")

    chunks = []
    start = 0.0
    while start < duration:
        end = min(duration, start + chunk_seconds)
        # Avoid creating a final chunk containing almost nothing but overlap.
        if 0 < duration - end <= max(20, overlap_seconds + 5):
            end = duration
        chunks.append(Chunk(len(chunks) + 1, round(start, 3), round(end, 3)))
        if end >= duration:
            break
        start = end - overlap_seconds
    return chunks


def detect_silence_cut(source: Path, desired_end: float, lookback: float = 45.0) -> float | None:
    """Find a real silence near the upload boundary, using FFmpeg only.

    Silence boundaries are within the source timeline. Selecting a cut inside
    an observed silent region lets adjacent requests meet without overlap.
    When no quiet interval is found, the caller retains its overlap instead.
    """
    scan_start = max(0.0, desired_end - lookback)
    scan_length = desired_end - scan_start
    if scan_length < 1:
        return None
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info",
        "-ss", str(scan_start), "-i", str(source), "-t", str(scan_length),
        "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-af", "silencedetect=noise=-35dB:d=0.6", "-f", "null", "-",
    ]
    process = subprocess.run(command, capture_output=True, text=True, check=True)
    # FFmpeg provides silence end and duration; use the middle of the region.
    candidates: list[float] = []
    for end_str, duration_str in re.findall(
        r"silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)",
        process.stderr,
    ):
        relative_center = float(end_str) - float(duration_str) / 2
        center = scan_start + relative_center
        if scan_start + 1 <= center <= desired_end - 1:
            candidates.append(center)
    return round(max(candidates), 3) if candidates else None


def plan_audio_chunks(
    source: Path, duration: float, chunk_seconds: int,
    overlap_seconds: int = 3,
) -> list[Chunk]:
    """Minimize splits, prefer silence, retain overlap for active speech."""
    if duration <= chunk_seconds:
        return plan_chunks(duration, chunk_seconds, overlap_seconds)
    if chunk_seconds < 1 or overlap_seconds < 0 or overlap_seconds >= chunk_seconds / 4:
        raise ValueError("잘못된 전사 분할 설정입니다.")
    result: list[Chunk] = []
    start = 0.0
    while start < duration:
        desired_end = min(duration, start + chunk_seconds)
        if desired_end >= duration:
            end = duration
            next_start = end
        else:
            cut = detect_silence_cut(source, desired_end) if chunk_seconds >= 60 else None
            if cut is not None and cut > start + min(30, chunk_seconds / 4):
                end = cut
                next_start = end
            else:
                end = desired_end
                next_start = end - overlap_seconds
        result.append(Chunk(len(result) + 1, round(start, 3), round(end, 3)))
        if end >= duration:
            break
        start = next_start
    return result


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as infile:
        for block in iter(lambda: infile.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_text_atomic(path: Path, content: str) -> None:
    temp = path.with_name(path.name + ".part")
    try:
        temp.write_text(content, encoding="utf-8")
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()


def render_chunk(
    source: Path, chunk: Chunk, destination: Path, *, is_last: bool = False,
) -> None:
    """Copy audio packets with accurate boundaries, without re-encoding.

    Input-side -ss seeks to an earlier container/keyframe boundary, especially
    in Ogg/WebM, which can duplicate seconds of audio between chunks. Output-
    side -ss discards packets up to the requested boundary without decoding.
    Omit -ss for the first chunk to retain encoder priming packets, and omit
    -t for the last to avoid losing a trailing packet in some containers.
    """
    temp = destination.with_name(destination.stem + ".part" + destination.suffix)
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-y", "-i", str(source),
    ]
    if chunk.start > 0:
        command.extend(["-ss", str(chunk.start)])
    if not is_last:
        command.extend(["-t", str(chunk.duration)])
    command.extend([
        "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-c:a", "copy", str(temp),
    ])
    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
        if not temp.is_file() or temp.stat().st_size <= 0:
            raise ValueError(f"{chunk.name}번 구간이 비어 있습니다.")
        temp.replace(destination)
    finally:
        if temp.exists():
            temp.unlink()


def prepare_stream_copy_chunks(
    source: Path, duration: float, initial_seconds: int,
    overlap_seconds: int, destination: Path,
    *, retain_chunks: bool = True, target_bytes: int | None = None,
) -> list[Chunk]:
    """Preflight every chunk's actual bytes before making any paid API calls.

    For VBR audio or high-overhead containers, shrink the planned duration and
    try again. The source packets are copied unchanged; there is no lossy
    conversion or audio re-encoding.
    """
    seconds = initial_seconds
    target_bytes = model_limits().target_bytes if target_bytes is None else target_bytes
    with tempfile.TemporaryDirectory(prefix="scribeflow-copy-") as directory:
        scratch = Path(directory)
        while True:
            for previous in scratch.iterdir():
                previous.unlink()
            # Short chunks cannot accommodate a full three-second overlap.
            effective_overlap = min(overlap_seconds, max(0, (seconds - 1) // 4))
            chunks = plan_audio_chunks(source, duration, seconds, effective_overlap)
            oversized = False
            for chunk in chunks:
                path = scratch / f"{chunk.name}{source.suffix.lower()}"
                render_chunk(source, chunk, path, is_last=chunk.index == len(chunks))
                if path.stat().st_size > target_bytes:
                    oversized = True
                    break
                if not retain_chunks:
                    path.unlink()
            if not oversized:
                destination.mkdir(parents=True, exist_ok=True)
                for path in scratch.iterdir():
                    path.replace(destination / path.name)
                return chunks
            if seconds == 1:
                raise ValueError(
                    "무재인코딩 1초 구간도 업로드 한도를 초과합니다. "
                    "원본을 자동으로 손실 재인코딩하지 않습니다."
                )
            seconds = max(1, int(seconds * 0.75))


def publish_prepared_chunk(source: Path, destination: Path) -> None:
    """Install a validated chunk atomically, without duplicating large files.

    A rename on the same filesystem is instantaneous and does not make another
    copy of the audio. For separate filesystems, copy via a temporary name so
    a crash cannot leave a truncated chunk that a resume would upload.
    """
    try:
        source.replace(destination)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        temp = destination.with_name(destination.name + ".part")
        try:
            shutil.copyfile(source, temp)
            temp.replace(destination)
        finally:
            if temp.exists():
                temp.unlink()


def clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    hours, rem = divmod(whole, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def transcribe_file(
    source: Path, output: Path, chunk_seconds: int | None = None,
    overlap_seconds: int = 3, language: str = "auto",
    keywords: tuple[str, ...] = (), prompt: str = "",
    *, model: str | None = None, retain_chunks: bool = True, detail: str = "plain", before_request=None,
    origin: Origin | None = None,
) -> Path:
    """Transcribe the original file when possible, otherwise stream-copy chunks."""
    model = model or configured_model()
    spec = model_spec(model)
    adapter = _ADAPTERS[spec.provider]
    normalize_transcription_model(model, prompt, keywords=keywords, language=language)
    detail = normalize_transcription_detail(model, detail)
    source = source.expanduser().resolve(strict=True)
    output = output.expanduser().resolve()
    info = inspect_audio(source)
    if source.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise ValueError(
            f"지원하지 않는 파일 형식입니다: {source.suffix}. "
            "ScribeFlow는 손실 재인코딩을 자동으로 하지 않습니다."
        )
    if chunk_seconds is not None and chunk_seconds < 1:
        raise ValueError("구간 길이는 최소 1초입니다.")
    if overlap_seconds < 0:
        raise ValueError("겹침 길이는 0초 이상이어야 합니다.")

    limits = model_limits(model, detail)
    max_bytes, target_bytes, max_seconds = limits.max_bytes, limits.target_bytes, limits.max_seconds
    direct = info["size_bytes"] <= max_bytes and (
        chunk_seconds is None or chunk_seconds >= info["duration_seconds"]
    ) and (max_seconds is None or info["duration_seconds"] <= max_seconds)
    if not direct and info["audio_tracks"] != 1:
        raise ValueError(
            "분할이 필요한 다중 오디오 트랙 파일은 지원하지 않습니다. "
            "한 트랙만 선택하면 다른 트랙의 발화가 유실될 수 있습니다."
        )
    source_sha256 = origin.sha256 if origin else hash_file(source)
    base_config = {
        "schema": 2,
        "source_filename": source.name,
        "source_sha256": source_sha256,
        "source_size": origin.size_bytes if origin else info["size_bytes"],
        "duration_seconds": info["duration_seconds"],
        "model": model,
        "encoding": "original" if direct else "stream-copy",
        "language": language,
        "keywords": list(keywords),
        "prompt": prompt,
        "chunk_seconds": chunk_seconds,
        "overlap_seconds": overlap_seconds,
        **({"detail": detail} if detail != "plain" else {}),
        **({"audio_extraction": origin.extraction} if origin else {}),
    }
    manifest = output / "manifest.json"
    chunk_dir = output / "audio_chunks"
    result_dir = output / "transcripts"

    if manifest.exists():
        previous = json.loads(manifest.read_text(encoding="utf-8"))
        chunks = [Chunk(**data) for data in previous.get("chunks", [])]
        # A larger new limit must not replace a previously paid split plan.
        # Preserve its original encoding and cached results.
        if previous.get("encoding") in ("original", "stream-copy"):
            base_config["encoding"] = previous["encoding"]
        direct = base_config["encoding"] == "original"
        config = {**base_config, "chunks": [chunk.as_dict() for chunk in chunks]}
        if not chunks or config != previous:
            raise ValueError(
                "이 출력 폴더의 원본 파일 또는 전사 설정이 다릅니다. "
                "다른 출력 폴더를 사용하세요."
            )
    else:
        if output.exists() and any(output.iterdir()):
            raise ValueError("출력 폴더에 다른 파일이 있습니다. 빈 폴더를 지정하세요.")
        if direct:
            chunks = [Chunk(1, 0.0, round(info["duration_seconds"], 3))]
            config = {**base_config, "chunks": [chunk.as_dict() for chunk in chunks]}
            output.mkdir(parents=True, exist_ok=True)
            write_text_atomic(
                manifest, json.dumps(config, ensure_ascii=False, indent=2)
            )
        else:
            seconds = chunk_seconds if chunk_seconds is not None else auto_chunk_seconds(
                info["duration_seconds"], info["size_bytes"],
                max_bytes=max_bytes, target_bytes=target_bytes,
                headroom=limits.headroom,
            )
            if max_seconds is not None:
                seconds = min(seconds, max_seconds - limits.margin_seconds)
            # Validate the complete split off to the side before touching the
            # resumable output directory. A crash during preflight cannot leave
            # audio_chunks without a manifest and permanently block retry.
            with tempfile.TemporaryDirectory(prefix="scribeflow-validated-") as directory:
                stage = Path(directory)
                chunks = prepare_stream_copy_chunks(
                    source, info["duration_seconds"], seconds,
                    overlap_seconds, stage, retain_chunks=retain_chunks,
                    target_bytes=target_bytes,
                )
                config = {**base_config, "chunks": [chunk.as_dict() for chunk in chunks]}
                output.mkdir(parents=True, exist_ok=True)
                write_text_atomic(
                    manifest, json.dumps(config, ensure_ascii=False, indent=2)
                )
                chunk_dir.mkdir(exist_ok=True)
                for prepared in stage.iterdir():
                    publish_prepared_chunk(prepared, chunk_dir / prepared.name)

    chunk_dir.mkdir(exist_ok=True)
    result_dir.mkdir(exist_ok=True)

    # Keep the original chunk plan immutable. A journal records only paid
    # submissions and confirmed subdivisions; successful leaf results survive
    # local resume. A Cloud Run job's existing uncertain-inference protection
    # still applies if the whole ephemeral worker is lost.
    journal_path = output / "attempts.json"
    journal = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
    # Reserve all additional audio when a split is planned, not just completed
    # calls. Across this recording extra submitted duration cannot exceed the
    # original planned duration (including its ordinary overlap).
    budget = sum(c.duration for c in chunks)

    def persist(name, state):
        journal[name] = state
        write_text_atomic(journal_path, json.dumps(journal, ensure_ascii=False, indent=2))

    def remaining_budget():
        reserved = sum(end - start for entry in journal.values()
                       if entry.get("state") == "split"
                       for start, end in entry["ranges"])
        return max(0.0, budget - reserved)

    def release(path):
        if path != source:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                print(f"주의: 전사 완료 구간 캐시 정리 실패: {exc}", file=sys.stderr)

    client = None

    def run_chunk(chunk: Chunk, name: str, depth: int, use_original: bool):
        nonlocal client
        result_path = result_dir / (name + ".json")
        audio_path = source if use_original else chunk_dir / (name + source.suffix.lower())
        if result_path.exists():
            release(audio_path)
            return json.loads(result_path.read_text(encoding="utf-8"))
        if depth == 0 and result_path.with_suffix(".txt").exists():
            release(audio_path)
            return {"text": result_path.with_suffix(".txt").read_text(encoding="utf-8"), "languages": []}
        state = journal.get(name)
        if state is not None and state.get("state") != "split":
            raise RuntimeError("Previous paid request is incomplete or uncertain; inspect the existing result before retrying.")
        if state is None:
            if not use_original and not audio_path.exists():
                render_chunk(source, chunk, audio_path,
                             is_last=chunk.end >= chunks[-1].end)
            if not (0 < audio_path.stat().st_size <= max_bytes):
                raise ValueError(f"{name} audio chunk exceeds the validated upload cap")
            if max_seconds is not None and chunk.duration > max_seconds:
                raise ValueError("Existing audio chunk exceeds the current model duration cap")
            if before_request is not None:
                before_request()
            if client is None:
                client = adapter.create_client()
            print(f"[{name}] {clock(chunk.start)}~{clock(chunk.end)} transcription request",
                  file=sys.stderr, flush=True)
            # Write before the provider call. No automatic replay after an
            # ambiguous network error, process loss or interrupted cache write.
            persist(name, {"state": "submitted"})
            started = time.monotonic()
            observations = {"scribeflow_version": __version__, "audio_size_bytes": audio_path.stat().st_size}
            if revision := build_revision():
                observations["build_revision"] = revision
            try:
                text, detected_languages = adapter.transcribe_chunk(
                    client, audio_path, model=model, language=language, keywords=keywords,
                    prompt=prompt, detail=detail, chunk_index=chunk.index, observations=observations,
                )
            except Exception as exc:
                if refusal := adapter.refusal_reason(exc):
                    # Nothing was processed, so a later attempt may safely send this range again.
                    del journal[name]
                    write_text_atomic(journal_path, json.dumps(journal, ensure_ascii=False, indent=2))
                    raise ProviderRefused(model_spec(model).provider, refusal) from exc
                reason = adapter.confirmed_split_reason(exc, chunk.duration)
                # Advanced speaker/word offsets remain segment-local. Keep
                # their conservative limits and do not silently degrade them.
                if (detail != "plain" or info["audio_tracks"] != 1
                        or depth >= MAX_FALLBACK_DEPTH or chunk.duration < 2
                        or reason is None
                        or remaining_budget() + 0.001 < chunk.duration):
                    raise
                midpoint = (chunk.start + chunk.end) / 2
                cut = detect_silence_cut(
                    source, midpoint, min(45.0, chunk.duration / 4)
                ) if chunk.duration >= 60 else None
                if cut is not None and chunk.start < cut < chunk.end:
                    second_start = cut
                else:
                    cut = round(midpoint, 3)
                    # Use overlap when affordable. If the extra-duration
                    # budget is tight, a lossless adjoining cut is safer
                    # than exceeding it or dropping part of the recording.
                    overlap = min(overlap_seconds, chunk.duration / 8,
                                  max(0.0, remaining_budget() - chunk.duration))
                    second_start = round(max(chunk.start, cut - overlap), 3)
                observations["elapsed_seconds"] = round(time.monotonic() - started, 3)
                state = {"state": "split", "ranges": [
                    [chunk.start, cut], [second_start, chunk.end],
                ], "reason": reason, "request": observations}
                persist(name, state)
                release(audio_path)
                print(f"[{name}] confirmed provider limit/empty response; subdividing only this range",
                      file=sys.stderr, flush=True)
            else:
                if not isinstance(text, str):
                    raise RuntimeError("API에서 텍스트 결과를 받지 못했습니다.")
                observations["elapsed_seconds"] = round(time.monotonic() - started, 3)
                result = {"text": text.strip(), "languages": [
                    code for code in detected_languages
                    if isinstance(code, str) and re.fullmatch(r"[A-Za-z]+(?:-[A-Za-z0-9]+)*", code)
                ], "request": observations}
                write_text_atomic(result_path, json.dumps(result, ensure_ascii=False))
                release(audio_path)
                return result
        # Resume an existing split, or execute the newly reserved child ranges.
        # Persist each successful child before moving to the next one.
        children = []
        for number, (start, end) in enumerate(state["ranges"], 1):
            child = Chunk(chunk.index, start, end)
            children.append((child, run_chunk(child, f"{name}-{number}", depth + 1, False)))
        segments = []
        languages = []
        for child, result in children:
            segments.extend(result.get("segments", [
                {"start": child.start, "end": child.end, "text": result["text"]}
            ]))
            languages.extend(result["languages"])
        result = {"text": "\n".join(r["text"] for _, r in children),
                  "languages": list(dict.fromkeys(languages)), "segments": segments}
        write_text_atomic(result_path, json.dumps(result, ensure_ascii=False))
        release(audio_path)
        return result

    try:
        for chunk in chunks:
            run_chunk(chunk, chunk.name, 0, direct)
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()

    return output
