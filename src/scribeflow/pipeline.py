"""Publish one transcript beside its audio, keeping work out of user folders.

Local files use the filesystem; Drive transcriptions delegate to the same
ID-based official Google Drive MCP workflow as the Cloud Run worker.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from math import ceil
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .cache import clean_cache, download_workspace, job_lock, retain_failed_cache
from .cloud_run import normalize_language, normalize_output_format, normalize_transcription_context, normalize_transcription_model, normalize_transcription_detail, transcription_variant
from .models import configured_model, model_spec
from .drive_lookup import local_drive, scan_drive
from .engine import (
    SUPPORTED_SUFFIXES,
    clock,
    hash_file,
    transcribe_file,
)
from .formatting import format_paragraphs
from .media import MediaError, Origin, extract_audio
from .provenance import (
    TranscriptMetadata, build_revision, can_upgrade_transcript,
    source_fingerprint, stamp_transcript, transcript_model, transcript_detail, transcript_source_name,
)

@dataclass(frozen=True)
class Paths:
    source: str
    transcript: str
    remote: bool


@dataclass(frozen=True)
class Replacement:
    source_sha256: str
    transcript_sha256: str


def _drive_file_id(source: str) -> str | None:
    """Recognize user-supplied Google Drive file links or bare file IDs."""
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", source):
        return source
    parts = urlparse(source)
    if parts.scheme not in {"http", "https"} or parts.netloc != "drive.google.com":
        return None
    match = re.fullmatch(r"/file/d/([A-Za-z0-9_-]{20,})(?:/.*)?", parts.path)
    if match:
        return match.group(1)
    if parts.path in {"/open", "/uc"}:
        value = parse_qs(parts.query).get("id", [None])[0]
        if value and re.fullmatch(r"[A-Za-z0-9_-]{20,}", value):
            return value
    raise ValueError("지원하지 않는 Google Drive 파일 URL입니다.")


def _require_supported_audio_path(path: str) -> None:
    suffix = posixpath.splitext(path)[1].lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ValueError(
            f"지원하지 않는 오디오 확장자입니다: {suffix or '(없음)'}. "
            "ScribeFlow는 손실 재인코딩을 자동 수행하지 않습니다."
        )


def paths_for(source: str, output: str | None = None, *, output_format: str = "txt") -> Paths:
    output_format = normalize_output_format(output_format)
    file_id = _drive_file_id(source)
    if file_id:
        record = local_drive().metadata(file_id)
        title = record["title"]
        _require_supported_audio_path(title)
        destination = output or title[:-len(Path(title).suffix)] + "." + output_format
        if Path(destination).name != destination or not destination.lower().endswith("." + output_format):
            raise ValueError("Specify a filename in the selected output format.")
        return Paths(f"https://drive.google.com/file/d/{file_id}/view", destination, True)
    if source.startswith("gdrive:"):
        raise ValueError("Use the Google Drive file ID or URL instead of an rclone path.")
    _require_supported_audio_path(source)
    source_path = Path(source).expanduser().resolve()
    if output is not None and (_drive_file_id(output) or output.startswith("gdrive:")):
        raise ValueError("로컬 입력과 원격 출력을 섞지 마세요.")
    destination_path = (
        Path(output).expanduser().resolve() if output else source_path.with_suffix("." + output_format)
    )
    if destination_path.suffix.lower() != "." + output_format:
        raise ValueError(f"결과 파일은 .{output_format} 확장자여야 합니다.")
    if destination_path.parent != source_path.parent:
        raise ValueError("전사문은 원본과 같은 폴더에 저장해야 합니다.")
    if source_path == destination_path:
        raise ValueError("입력 파일과 출력 파일을 동일하게 지정할 수 없습니다.")
    return Paths(str(source_path), str(destination_path), False)


def cache_root() -> Path:
    custom = os.environ.get("SCRIBEFLOW_CACHE_DIR")
    if custom:
        return Path(custom).expanduser().resolve()
    # Editable source checkouts keep ScribeFlow's temporary data self-contained.
    # A packaged installation remains free to use the OS-standard cache dir.
    project_root = Path(__file__).resolve().parents[2]
    if (project_root / "pyproject.toml").is_file() and (
        project_root / "src" / "scribeflow"
    ).is_dir():
        return project_root / ".scribeflow" / "cache"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ScribeFlow"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ScribeFlow" / "Cache"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "scribeflow"


def _transcribe_drive_cli(
    source: str, output: str | None, *, requested_id: str,
    cache: Path, output_format: str, replace_existing: bool,
    transcript_file_id: str | None, **hints,
) -> dict:
    from .drive_transcription import DriveTranscriptionError, transcribe_drive

    drive = local_drive()
    lock_key = hashlib.sha256(("drive:" + requested_id).encode()).hexdigest()
    with download_workspace(cache, lock_key) as directory:
        try:
            result = transcribe_drive(
                drive.credential, requested_id, Path(directory), output_format=output_format,
                replace_existing=replace_existing, transcript_file_id=transcript_file_id or "",
                output_name=output, elicitation_handler=drive.elicitation_handler,
                binary_transfer=drive.binary_transfer, **hints,
            )
        except DriveTranscriptionError as exc:
            if isinstance(exc.__cause__, MediaError):
                print(f"안내: {exc}", file=sys.stderr)
            return {"ok": False, "status": exc.code, "source": source, "transcript": None}
    return {**result, "source": source, "transcript": result.get("transcript_name")}


def ensure_free_destination(paths: Paths) -> None:
    occupied = Path(paths.transcript).exists()
    if occupied:
        raise FileExistsError(
            f"이미 전사문 파일이 존재합니다: {paths.transcript}\n"
            "기존 파일은 덮어쓰지 않습니다. 다시 전사하려면 --output으로 "
            "같은 폴더의 다른 이름을 지정하세요."
        )


def _publish_local(contents: str, destination: Path, *, replace: bool = False) -> None:
    """Publish atomically after the caller has selected and verified a replacement."""
    if not destination.parent.is_dir():
        raise FileNotFoundError(f"저장할 폴더가 없습니다: {destination.parent}")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent,
            prefix=".scribeflow-", suffix=".part", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            temporary.chmod(destination.stat().st_mode & 0o777)
            os.replace(temporary, destination)
        else:
            os.link(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class NoSpeechDetectedError(ValueError):
    """No recognizable speech was returned; do not publish a blank TXT."""


def assemble_transcript(
    job_dir: Path, chunks: list[dict], *, output_format: str = "txt", detail: str = "plain",
) -> tuple[str, tuple[str, ...]]:
    """Join cached speech and collect the languages reported for its chunks."""
    segments = []
    languages: list[str] = []
    for chunk in chunks:
        result_path = job_dir / "transcripts" / f"{chunk['index']:04d}.json"
        if result_path.exists():
            result = json.loads(result_path.read_text(encoding="utf-8"))
            languages.extend(result["languages"])
            ranges = result.get("segments", [{**chunk, "text": result["text"]}])
        else:
            # Older resumable jobs cached the text alone.
            ranges = [{**chunk, "text": result_path.with_suffix(".txt").read_text(encoding="utf-8").strip()}]
        for item in ranges:
            text = item["text"]
            if not text:
                continue
            text = format_paragraphs(text).strip() if detail == "plain" else text.strip()
            start = clock(item["start"])
            end = clock(ceil(item["end"]))
            heading = "## " if output_format == "md" else ""
            segments.append(f"{heading}[{start}–{end}]\n{text}")
    text = "\n\n".join(segments)
    return (text + "\n" if text else ""), tuple(dict.fromkeys(languages))


def collect_run_metadata(job_dir: Path, manifest: dict, *, output_format: str,
                         elapsed_seconds: float, source_drive_file_id: str | None = None) -> dict:
    """Summarize the existing immutable plan and paid-attempt journal.

    Older cached results can lack a request journal or provider observations.
    Do not turn missing history into zero calls or invented usage.
    """
    journal_path = job_dir / "attempts.json"
    journal = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
    requests = []

    def visit(name, start, end):
        state = journal.get(name, {})
        split = state.get("state") == "split"
        result_path = job_dir / "transcripts" / (name + ".json")
        result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() and not split else {}
        observed = state.get("request") if split else result.get("request")
        entry = {"chunk": name, "start_seconds": start, "end_seconds": end,
                 "encoding": manifest.get("encoding") if "-" not in name else "stream-copy",
                 "outcome": "subdivided" if split else "completed"}
        if not state:
            entry["outcome"] = "cached_untracked"
        if split:
            entry["fallback_reason"] = state.get("reason")
        if isinstance(observed, dict):
            entry.update(observed)
        requests.append(entry)
        if split:
            for i, (a, b) in enumerate(state["ranges"], 1):
                visit(f"{name}-{i}", a, b)

    for chunk in manifest["chunks"]:
        visit(f"{chunk['index']:04d}", chunk["start"], chunk["end"])
    tracked = sum(r["outcome"] != "cached_untracked" for r in requests)
    fallback_count = sum(r["outcome"] == "subdivided" for r in requests)
    run = {
        "schema": 1, "language": manifest.get("language"),
        "keywords": manifest.get("keywords"), "prompt": manifest.get("prompt"),
        "detail": manifest.get("detail", "plain"),
        "output_format": output_format, "requested_chunk_seconds": manifest.get("chunk_seconds"),
        "configured_overlap_seconds": manifest.get("overlap_seconds"),
        "planned_chunk_count": len(manifest["chunks"]),
        "api_request_count": tracked if tracked == len(requests) else None,
        "recorded_request_count": tracked,
        "fallback_count": fallback_count if tracked == len(requests) else None,
        "processing_elapsed_seconds": round(elapsed_seconds, 3),
        "requests": requests,
    }
    if revision := build_revision():
        run["build_revision"] = revision
    if manifest.get("audio_extraction"):
        run["audio_extraction"] = manifest["audio_extraction"]
    if source_drive_file_id:
        run["source_drive_file_id"] = source_drive_file_id
    execution = os.environ.get("CLOUD_RUN_EXECUTION", "")
    if re.fullmatch(r"[a-z][a-z0-9-]{0,100}", execution):
        run["cloud_run_execution"] = execution
    return run


def transcribe(
    source: str,
    output: str | None = None,
    *,
    language: str = "auto",
    keywords: tuple[str, ...] = (),
    prompt: str = "",
    chunk_seconds: int | None = None,
    overlap_seconds: int = 3,
    replace_existing: bool = False,
    transcript_file_id: str | None = None,
    output_format: str = "txt",
    source_filename: str | None = None,
    source_drive_file_id: str | None = None,
    retain_chunks: bool = True,
    model: str | None = None,
    detail: str = "plain",
    before_request=None,
    origin: Origin | None = None,
) -> dict:
    """Create exactly one adjacent TXT or Markdown file; preserve failed jobs for retry."""
    keywords, prompt = normalize_transcription_context(keywords, prompt)
    language = normalize_language(language)
    requested_id = _drive_file_id(source)
    output_format = normalize_output_format(output_format)
    if source.startswith("gdrive:"):
        raise ValueError("Use the Google Drive file ID or URL instead of an rclone path.")
    remote = bool(requested_id)
    if transcript_file_id and (
        not replace_existing or not remote
        or not re.fullmatch(r"[A-Za-z0-9_-]{10,}", transcript_file_id)
    ):
        raise ValueError("A Drive transcript file ID requires remote replacement mode")
    model = model or configured_model()
    normalize_transcription_model(model, prompt, keywords=keywords, language=language)
    detail = normalize_transcription_detail(model, detail)
    keep_failed = retain_failed_cache()
    cache = cache_root()
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    clean_cache(cache)
    if remote:
        if before_request is not None:
            raise ValueError("Connection checkpoints require a staged local audio file")
        return _transcribe_drive_cli(
            source, output, requested_id=requested_id, cache=cache, output_format=output_format,
            replace_existing=replace_existing, transcript_file_id=transcript_file_id,
            language=language, keywords=keywords, prompt=prompt,
            chunk_seconds=chunk_seconds, overlap_seconds=overlap_seconds,
            **({"model": model} if model != configured_model() else {}),
            **({"detail": detail} if detail != "plain" else {}),
        )
    default_output = output is None
    if default_output and source_filename is None and (not replace_existing or detail != "plain"):
        variant = transcription_variant(model, detail)
        if variant:
            original = Path(source).expanduser().resolve()
            output = str(original.with_name(original.stem + variant + "." + output_format))
    paths = paths_for(source, output, output_format=output_format)
    # Default TXT and Markdown are one logical output, not two billable jobs.
    alternate = None
    if default_output and not replace_existing:
        alternate = str(Path(paths.transcript).with_suffix(".md" if output_format == "txt" else ".txt"))
    lock_target = str(Path(paths.transcript).with_suffix(""))
    output_lock_key = hashlib.sha256(("destination:\n" + lock_target).encode()).hexdigest()
    with job_lock(cache, output_lock_key):
        result = _transcribe_locked(
            paths, cache, language=language, keywords=keywords, prompt=prompt,
            chunk_seconds=chunk_seconds, overlap_seconds=overlap_seconds,
            keep_failed=keep_failed, model=model, replace_existing=replace_existing,
            source_filename=source_filename, retain_chunks=retain_chunks,
            **({"source_drive_file_id": source_drive_file_id} if source_drive_file_id else {}),
            alternate_transcript=alternate,
            **({"origin": origin} if origin else {}),
            **({"detail": detail} if detail != "plain" else {}),
            **({"before_request": before_request} if before_request is not None else {}),
        )
    original = Path(paths.source)
    if default_output and source_filename is None and result["status"] == "source_mismatch":
        occupied = Path(paths.transcript).read_text(encoding="utf-8-sig")
        if transcript_source_name(occupied) not in (None, original.name):
            # meeting.mp4 and meeting.m4a share meeting.txt; the later one becomes meeting.mp4.txt.
            variant = "" if replace_existing and detail == "plain" else transcription_variant(model, detail)
            return transcribe(
                source, str(original.with_name(original.name + variant + "." + output_format)),
                language=language, keywords=keywords, prompt=prompt, chunk_seconds=chunk_seconds,
                overlap_seconds=overlap_seconds, replace_existing=replace_existing,
                output_format=output_format, retain_chunks=retain_chunks, model=model, detail=detail,
                before_request=before_request,
            )
    return result


@contextmanager
def _engine_input(source: Path, cache: Path, signature: str, source_sha: str, origin: Origin | None):
    """Yield the audio to transcribe; a local video's sound exists only for this block."""
    if origin is None:
        key = hashlib.sha256(("sound:" + signature).encode()).hexdigest()
        with download_workspace(cache, key) as directory:
            extracted = extract_audio(source, directory)
            if extracted:
                yield extracted[0], Origin(source_sha, source.stat().st_size, extracted[1])
                return
    yield source, origin


def _transcribe_locked(
    paths: Paths, cache: Path, *, language: str, keywords: tuple[str, ...],
    prompt: str, chunk_seconds: int | None, overlap_seconds: int,
    keep_failed: bool, model: str, replace_existing: bool,
    source_filename: str | None = None, retain_chunks: bool = True,
    alternate_transcript: str | None = None, detail: str = "plain",
    source_drive_file_id: str | None = None,
    before_request=None, origin: Origin | None = None,
) -> dict:
    """Select one local output while holding the destination lock."""
    local_source = Path(paths.source).resolve(strict=True)
    source_sha = origin.sha256 if origin else hash_file(local_source)
    replacement = None
    previous_model = None
    matches = []
    conflict = None
    for destination in (paths.transcript, alternate_transcript):
        if not destination or not Path(destination).is_file():
            continue
        data = Path(destination).read_bytes()
        old = data.decode("utf-8-sig")
        previous_sha = source_fingerprint(old)
        if previous_sha == source_sha:
            if (not replace_existing and model_spec(model).separate_output
                    and ((transcript_model(old) or {}).get("model_id") != model or transcript_detail(old) != detail)):
                return {"ok": False, "status": "destination_conflict", "transcript": destination}
            matches.append((destination, old, hashlib.sha256(data).hexdigest()))
        elif destination == paths.transcript:
            conflict = "source_mismatch" if previous_sha else "unverified_existing"
    if matches:
        reusable = [] if replace_existing else [
            match for match in matches if not can_upgrade_transcript(match[1], model)
        ]
        destination, old, digest = (reusable or matches)[0]
        previous_model = (transcript_model(old) or {}).get("model_id")
        if reusable:
            return {"ok": True, "status": "skipped_existing", "source": paths.source,
                    "transcript": destination, "url": None, "model": previous_model,
                    "output_format": Path(destination).suffix.lower()[1:], "transcript_file_id": None}
        paths = Paths(paths.source, destination, False)
        replacement = Replacement(source_sha, digest)
    elif conflict or replace_existing:
        return {"ok": False, "status": conflict or "replacement_missing", "transcript": paths.transcript}
    settings = {
        "model": model,
        "source_filename": local_source.name,
        "source_sha256": source_sha,
        "language": language,
        "keywords": list(keywords),
        "prompt": prompt,
        "chunk_seconds": chunk_seconds,
        "overlap_seconds": overlap_seconds,
        "audio_strategy": "original-or-stream-copy-v1",
        **({"detail": detail} if detail != "plain" else {}),
    }
    signature = hashlib.sha256(
        json.dumps(settings, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    job_dir = cache / "jobs" / signature
    with job_lock(cache, signature):
        # Recheck after lock acquisition to prevent duplicate API billing.
        if replacement is None:
            ensure_free_destination(paths)
        try:
            started = time.monotonic()
            with _engine_input(local_source, cache, signature, source_sha, origin) as (audio, identity):
                transcribe_file(
                    audio, job_dir, chunk_seconds=chunk_seconds,
                    overlap_seconds=overlap_seconds, language=language,
                    keywords=keywords, prompt=prompt, model=model,
                    **({"retain_chunks": False} if not retain_chunks else {}),
                    **({"detail": detail} if detail != "plain" else {}),
                    **({"before_request": before_request} if before_request is not None else {}),
                    **({"origin": identity} if identity else {}),
                )
            manifest = json.loads(
                (job_dir / "manifest.json").read_text(encoding="utf-8")
            )
            recognized, detected_languages = assemble_transcript(
                job_dir, manifest["chunks"],
                output_format=posixpath.splitext(paths.transcript)[1].lstrip(".").lower(),
                **({"detail": detail} if detail != "plain" else {}),
            )
            if not recognized.strip():
                raise NoSpeechDetectedError(
                    "음성에서 인식된 발언이 없습니다. "
                    "비어 있는 전사문은 생성하지 않았습니다."
                )
            contents = stamp_transcript(
                recognized,
                manifest["source_sha256"],
                TranscriptMetadata(
                    source_filename=source_filename or local_source.name,
                    source_size_bytes=manifest["source_size"],
                    duration_seconds=manifest["duration_seconds"],
                    provider=model_spec(manifest["model"]).provider,
                    model_id=manifest["model"],
                    completed_at=datetime.now(timezone.utc),
                    detected_languages=detected_languages,
                    detail=detail,
                    run=collect_run_metadata(
                        job_dir, manifest,
                        output_format=Path(paths.transcript).suffix.lower()[1:],
                        elapsed_seconds=time.monotonic() - started,
                        source_drive_file_id=source_drive_file_id,
                    ),
                ),
            )
            if (manifest["source_sha256"] != settings["source_sha256"]
                    or (origin is None and hash_file(local_source) != settings["source_sha256"])):
                raise ValueError("전사 중에 원본 음성이 변경되었습니다.")
            if replacement and hash_file(Path(paths.transcript)) != replacement.transcript_sha256:
                raise ValueError("전사 중에 기존 전사문이 변경되었습니다.")
            _publish_local(contents, Path(paths.transcript), replace=replacement is not None)
        except BaseException:
            # Paid text may be resumed; audio pieces are recreated from the source.
            shutil.rmtree(job_dir / "audio_chunks", ignore_errors=True)
            if not keep_failed and job_dir.is_dir():
                try:
                    shutil.rmtree(job_dir)
                except OSError as exc:
                    print(
                        f"주의: 실패한 작업의 임시 캐시를 정리하지 못했습니다: {exc}",
                        file=sys.stderr,
                    )
            raise
        finally:
            if job_dir.exists():
                os.utime(job_dir, None)
        # Mark the published job first so a future cleanup can immediately
        # reap its cache even if today's deletion hits a transient error.
        try:
            (job_dir / ".published").touch(exist_ok=True)
        except OSError:
            pass
        try:
            shutil.rmtree(job_dir)
        except OSError as exc:
            print(f"주의: 완료된 캐시 정리에 실패했습니다: {exc}", file=sys.stderr)
    status = ("replaced" if replace_existing else "upgraded") if replacement else "created"
    result = {
        "ok": True, "status": status, "source": paths.source,
        "output_format": Path(paths.transcript).suffix.lower()[1:],
        "transcript": paths.transcript, "model": model, "url": None,
        "transcript_file_id": None,
    }
    if status == "upgraded":
        result["previous_model"] = previous_model
    return result
