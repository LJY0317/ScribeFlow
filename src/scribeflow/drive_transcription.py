"""ID-based linked-account transcription; the local pipeline owns audio processing."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .cloud_run import normalize_output_format, normalize_transcription_model, normalize_transcription_detail, transcription_variant
from .drive_mcp import DriveApprovalChallenge, DriveApprovalRequired, DriveMCP, DriveMCPError, is_google_doc, quote_query
from .drive_history import can_upgrade_record, find_moved_matches, read_candidate as _read_candidate, record_format, transcript_title
from .engine import SUPPORTED_SUFFIXES, alternative_model
from .models import ProviderRefused, ProvidersUnavailable, configured_model, model_spec, refusal_records
from .media import MediaError, Origin, extract_audio
from .linked_drive import can_add_to_folder
from .pipeline import transcribe
from .provenance import model_upgrade_recommended, source_fingerprint, transcript_model, transcript_detail, transcript_source_name


class DriveTranscriptionError(ValueError):
    """A known job outcome whose code can safely be returned to the MCP client."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _output(record: dict, status: str, model: str | None = None) -> dict:
    file_id = record["id"]
    return {"ok": True, "status": status, "output_format": record_format(record),
            "transcript_file_id": file_id, "url": f"https://drive.google.com/file/d/{file_id}/view",
            "model": model, "transcript_name": record["title"],
            "transcript_parent_id": record.get("parentId")}


def _reuse_output(record: dict, data: bytes, requested_model: str, source: dict) -> dict:
    text = data.decode("utf-8-sig")
    recorded_model = (transcript_model(text) or {}).get("model_id")
    result = _output(record, "skipped_existing", recorded_model)
    result.update(requested_model=requested_model, detail=transcript_detail(text),
                  source_parent_id=source.get("parentId"))
    if can_upgrade_record(record, text, requested_model):
        result["upgrade_candidate_model"] = requested_model
    return result


def _matching(drive: DriveMCP, records: list[dict], source_sha: str) -> list[tuple[dict, bytes]]:
    matches = []
    for record in records:
        candidate = _read_candidate(drive, record)
        if candidate and candidate[1] == source_sha:
            matches.append((record, candidate[0]))
    return matches


def _siblings(drive: DriveMCP, source: dict, names: tuple[str, ...]) -> list[dict]:
    parent = source.get("parentId")
    if not parent:
        return []
    query = "trashed = false and parentId = " + quote_query(parent) + " and (" + " or ".join(
        "title = " + quote_query(name) for name in names
    ) + ")"
    return drive.search(query)


def _belongs_to_another_recording(drive: DriveMCP, records: list[dict], name: str) -> bool:
    """Only an identified transcript of a differently named file may be stepped around."""
    for record in records:
        candidate = _read_candidate(drive, record)
        recorded = transcript_source_name(candidate[0].decode("utf-8-sig")) if candidate else None
        if recorded is None or recorded == name:
            return False
    return True


def _one(matches: list[tuple[dict, bytes]]) -> tuple[dict, bytes] | None:
    # A converted copy beside its original file is not a second result.
    matches = [match for match in matches if not is_google_doc(match[0])] or matches
    if len(matches) > 1:
        raise DriveTranscriptionError("ambiguous_existing", "Multiple existing transcripts match the recording; select a transcript file ID.")
    return matches[0] if matches else None


def _editable(record: dict) -> bool:
    return (not is_google_doc(record) and bool(record.get("capabilities", {}).get("canEdit"))
            and not record.get("readOnly") and not record.get("trashed")
            and bool(record.get("etag")))


def _same_audio(before: dict, after: dict) -> bool:
    return (not after.get("trashed") and before["id"] == after["id"]
            and bool(before.get("etag")) and before["etag"] == after.get("etag"))


@dataclass(frozen=True, repr=False)
class PublicationDraft:
    """Only the metadata and completed text needed to finish one publication."""

    source: dict
    source_sha: str
    desired: str
    selected: dict | None
    old_sha: str | None
    data: bytes
    output_format: str
    model: str | None
    previous_model: str | None
    replace_existing: bool

    def payload(self) -> dict:
        # No access tokens, raw recording, full search response or original
        # transcript body. Store only the exact publication preconditions.
        def fields(record):
            return {k: record.get(k) for k in ("id", "title", "parentId", "etag")}
        return {"source": fields(self.source), "source_sha": self.source_sha,
                "desired": self.desired, "selected": fields(self.selected) if self.selected else None,
                "old_sha": self.old_sha, "text": self.data.decode("utf-8"),
                "output_format": self.output_format, "model": self.model,
                "previous_model": self.previous_model, "replace_existing": self.replace_existing}

    @classmethod
    def from_payload(cls, payload: dict):
        fields = dict(payload)
        fields["data"] = fields.pop("text").encode("utf-8")
        return cls(**fields)


def publish_prepared(drive: DriveMCP, draft: PublicationDraft, *, reconcile: bool = False,
                     verify_only: bool = False) -> dict:
    """Publish without inference, or reconcile a possibly completed write.

    In verify-only mode never create or revise anything. A lost write response
    is not evidence that it is safe to perform another write.
    """
    source, selected, data = draft.source, draft.selected, draft.data
    file_id, name, parent_id = source["id"], source["title"], source.get("parentId")
    desired, output_format = draft.desired, draft.output_format
    current = drive.metadata(file_id)
    if not _same_audio(source, current) or source_fingerprint(data.decode("utf-8")) != draft.source_sha:
        raise DriveTranscriptionError("source_changed", "The recording changed during transcription; no transcript was published.")
    mime_type = "text/markdown" if output_format == "md" else "text/plain"

    def output(record):
        status = ("replaced" if draft.replace_existing else "upgraded") if selected else "created"
        result = _output(record, status, draft.model)
        result.update(requested_model=draft.model, detail=transcript_detail(data.decode("utf-8")))
        if status == "upgraded":
            result["previous_model"] = draft.previous_model
        result["source_parent_id"] = parent_id
        return result

    if selected:
        fresh = drive.metadata(selected["id"])
        if (fresh.get("trashed") or Path(fresh["title"]).suffix.lower() != "." + output_format):
            raise DriveTranscriptionError("destination_changed", "The existing transcript is no longer in the requested format.")
        # Compare bytes on changed metadata and when verifying a lost response.
        unchanged = bool(selected.get("etag")) and selected["etag"] == fresh.get("etag")
        if not unchanged or verify_only:
            fresh_data = drive.read_blob(fresh)
            if (reconcile or verify_only) and fresh_data == data:
                return output(fresh)
            unchanged = hashlib.sha256(fresh_data).hexdigest() == draft.old_sha
        if verify_only:
            raise DriveTranscriptionError("publication_unconfirmed", "The previous write could not be confirmed; no new write was attempted.")
        if not _editable(fresh) or not unchanged:
            raise DriveTranscriptionError("destination_changed", "The existing transcript was edited or is no longer editable.")
        saved = drive.replace_text(fresh, data, mime_type)
        if saved.get("id") != selected["id"]:
            raise RuntimeError("Drive returned an unexpected transcript ID")
        return output(fresh)

    if current.get("parentId") != parent_id or current["title"] != name:
        raise DriveTranscriptionError("source_changed", "The recording moved or was renamed during transcription.")
    siblings = _siblings(drive, current, (desired,))
    if siblings:
        if (reconcile or verify_only) and len(siblings) == 1:
            candidate = siblings[0]
            if (candidate.get("mimeType") == mime_type and candidate.get("title") == desired
                    and candidate.get("parentId") == parent_id and not candidate.get("trashed")
                    and drive.read_blob(candidate) == data):
                return output(candidate)
        raise DriveTranscriptionError("destination_conflict", "The requested output appeared during transcription.")
    if verify_only:
        raise DriveTranscriptionError("publication_unconfirmed", "The previous write could not be confirmed; no new write was attempted.")
    saved = drive.create_text(parent_id, desired, data, mime_type)
    if not saved.get("id"):
        raise RuntimeError("Drive returned an unexpected upload result")
    return output({"id": saved["id"], "title": desired, "parentId": parent_id})


def _trash_candidate(drive: DriveMCP, file_id: str) -> tuple[dict, bool]:
    """The footer alone decides; Google enforces the account's own permissions."""
    record = drive.metadata(file_id)
    return record, bool(record.get("trashed") or _read_candidate(drive, record))


def trash_transcripts(drive: DriveMCP, file_ids: list[str]) -> dict:
    """Move files with a ScribeFlow footer to Trash; one refusal does not stop the others."""
    # Reading is slow and independent. Writes stay sequential and are never repeated.
    with ThreadPoolExecutor(max_workers=5) as pool:
        checks = [(file_id, pool.submit(_trash_candidate, drive, file_id)) for file_id in dict.fromkeys(file_ids)]
    results = []
    for file_id, check in checks:
        item = {"transcript_file_id": file_id}
        results.append(item)
        try:
            record, has_footer = check.result()
            item["transcript_name"] = record["title"]
            if has_footer and not record.get("trashed"):
                drive.call("trash_file", {"fileId": file_id})
            item["status"] = "trashed" if has_footer else "not_a_transcript"
        except DriveApprovalChallenge as challenge:
            challenge.document_version = record.get("etag")
            raise
        except DriveMCPError as exc:
            item.update(status="failed", reason="google_approval_required" if isinstance(exc, DriveApprovalRequired) else exc.reason)
    return {"ok": all(item["status"] == "trashed" for item in results), "files": results}


def transcribe_drive(credential, file_id: str, private: Path, *,
                     output_format: str = "txt", replace_existing: bool = False,
                     transcript_file_id: str = "", output_name: str | None = None,
                     elicitation_handler=None, binary_transfer=None, publish_callback=None,
                     before_inference=None, inference_refused=None, authorization_check=None, model: str | None = None,
                     detail: str = "plain", reuse_only: bool = False, refusals: tuple[ProviderRefused, ...] = (), **hints) -> dict:
    """One official Google MCP workflow for local and remote transcription.

    A provider that refuses the request (credits, limits, access) is replaced by
    another configured one. Ambiguous failures never are: they may have been charged.
    """
    output_format = normalize_output_format(output_format)
    if type(reuse_only) is not bool or (reuse_only and (replace_existing or transcript_file_id)):
        raise ValueError("Reuse-only requests cannot replace transcripts")
    drive = DriveMCP(credential, elicitation_handler=elicitation_handler, binary_transfer=binary_transfer,
                     **({"authorization_check": authorization_check} if authorization_check is not None else {}))
    source = drive.metadata(file_id)
    name = source["title"]
    suffix = Path(name).suffix.lower()
    if source.get("trashed") or suffix not in SUPPORTED_SUFFIXES:
        raise DriveTranscriptionError("unsupported_audio", "Select a supported, non-trashed audio file.")
    if not source.get("etag"):
        raise DriveTranscriptionError("missing_etag", "Google MCP must provide an exact source ETag.")
    stem = name[:len(name) - len(suffix)]
    model = model or configured_model()
    spec = model_spec(model)
    normalize_transcription_model(model, hints.get("prompt", ""), keywords=hints.get("keywords", ()), language=hints.get("language", "auto"))
    detail = normalize_transcription_detail(model, detail)
    # meeting.mp4 and meeting.m4a share meeting.txt; the later one becomes meeting.mp4.txt.
    full_stem = name
    if not output_name and (not replace_existing or detail != "plain"):
        stem += transcription_variant(model, detail)
        full_stem += transcription_variant(model, detail)
    desired = output_name or stem + "." + output_format
    if output_name and (Path(desired).name != desired or Path(desired).suffix.lower() != "." + output_format):
        raise ValueError("Output name must be a filename in the requested format")
    if output_name:
        names = (desired,)
    elif replace_existing:
        names = (desired, full_stem + "." + output_format)
    else:
        names = (stem + ".txt", stem + ".md", full_stem + ".txt", full_stem + ".md")
    previous_model = None
    # Local staging has a safe filename; the provenance keeps the actual Drive name.
    audio = private / ("audio" + suffix)
    # The MCP file schema does not contain Drive's SHA-256 checksum.
    # Read the chosen recording once, hash while decoding, and verify the
    # source version before paying for transcription.
    source_sha = drive.download_to(source, audio)
    if not _same_audio(source, drive.metadata(file_id)):
        raise DriveTranscriptionError("source_changed", "The recording changed during download.")
    selected = None
    old_data = None
    if transcript_file_id:
        if not replace_existing:
            raise ValueError("A transcript ID requires replacement mode")
        record = drive.metadata(transcript_file_id)
        if Path(record["title"]).suffix.lower() != "." + output_format:
            raise DriveTranscriptionError("format_mismatch", "Select the format of the existing transcript.")
        candidate = _read_candidate(drive, record)
        if not candidate or candidate[1] != source_sha:
            raise DriveTranscriptionError("source_mismatch", "The transcript does not identify this audio SHA-256.")
        selected, old_data = record, candidate[0]
    else:
        siblings = _siblings(drive, source, names)
        matches = _matching(drive, siblings, source_sha)
        if replace_existing:
            if not siblings:
                records = drive.search("trashed = false and title = " + quote_query(desired))
                matches = _matching(drive, records, source_sha)
            match = _one(matches)
            if match is None:
                raise DriveTranscriptionError("replacement_missing" if not siblings else "source_mismatch",
                                              "No matching existing transcript was found.")
            selected, old_data = match
        else:
            if spec.separate_output and any(
                ((transcript_model(data.decode("utf-8-sig")) or {}).get("model_id") != model
                 or transcript_detail(data.decode("utf-8-sig")) != detail)
                for _, data in matches
            ):
                raise DriveTranscriptionError("destination_conflict", "Model-specific output name is occupied by a different model or detail.")
            # Avoid a paid upgrade if any verified existing result is already
            # reusable (same, unknown, higher, or manually edited model output).
            reusable = [match for match in matches
                        if not can_upgrade_record(match[0], match[1].decode("utf-8-sig"), model)]
            candidates = reusable or matches
            preferred = [match for match in candidates if match[0]["title"] == desired]
            match = _one(preferred or candidates)
            if match:
                record, data = match
                previous_model = (transcript_model(data.decode("utf-8-sig")) or {}).get("model_id")
                if reusable or reuse_only or not _editable(record):
                    return _reuse_output(record, data, model, source)
                selected, old_data = match
                output_format = Path(record["title"]).suffix.lower()[1:]
            elif occupied := [record for record in siblings if record["title"] == desired]:
                alternative = full_stem + "." + output_format
                if (output_name or any(record["title"] == alternative for record in siblings)
                        or not _belongs_to_another_recording(drive, occupied, name)):
                    raise DriveTranscriptionError("destination_conflict", "The requested filename already exists but does not match the recording.")
                desired = alternative
            if not match and not output_name:
                moved = find_moved_matches(drive, names, source_sha,
                                           exclude={record["id"] for record in siblings})
                # A different provider or detail is a distinct requested variant.
                # Legacy SHA-only plain results with the expected name retain
                # the ordinary OpenAI reuse policy. Never auto-edit moved files.
                compatible = []
                for record, data in moved:
                    text = data.decode("utf-8-sig")
                    old_model = (transcript_model(text) or {}).get("model_id")
                    if (transcript_detail(text) == detail and
                            (old_model == model or (not spec.separate_output and
                             (model_upgrade_recommended(transcript_model(text), model) or
                              (old_model is None and transcript_title(record) in names))))):
                        compatible.append((record, data))
                preferred = [match for match in compatible if match[0]["title"] == desired]
                moved_match = _one(preferred or compatible)
                if moved_match:
                    record, data = moved_match
                    return _reuse_output(record, data, model, source)

    if reuse_only:
        return {"ok": True, "status": "reuse_not_found", "output_format": output_format, "requested_model": model}

    parent_id = source.get("parentId")
    if selected:
        if not _editable(selected):
            raise PermissionError("The existing transcript cannot be edited")
    elif not parent_id or not can_add_to_folder(drive.metadata(parent_id)):
        raise PermissionError("The connected account cannot create a transcript beside the recording")

    # Stop on a silent or ambiguous video before any paid-request marker, and
    # release the picture's disk space before splitting or uploading the sound.
    origin = None
    try:
        extracted = extract_audio(audio, private)
    except MediaError as exc:
        raise DriveTranscriptionError(exc.code, str(exc)) from exc
    if extracted:
        origin = Origin(source_sha, audio.stat().st_size, extracted[1])
        audio.unlink()
        audio = extracted[0]

    requested_model, refused = model, list(refusals)
    while True:
        if authorization_check is not None:
            authorization_check()
        if before_inference is not None:
            before_inference(output_format)
        try:
            result = transcribe(str(audio), output_format=output_format, source_filename=name,
                                source_drive_file_id=file_id,
                                retain_chunks=False, **({"origin": origin} if origin else {}),
                                **({"before_request": authorization_check} if authorization_check is not None else {}),
                                **({"model": model} if model != configured_model() else {}),
                                **({"detail": detail} if detail != "plain" else {}), **hints)
            break
        except ProviderRefused as exc:
            refused.append(exc)
            if inference_refused is not None:
                inference_refused()
            model = alternative_model(refused, detail)
            if model is None:
                raise ProvidersUnavailable(refused) from exc
        if hints.get("prompt") and not model_spec(model).context_prompt:
            hints["prompt"] = ""
        if spec.separate_output and not replace_existing and not output_name:
            # The requested model's own file name would be wrong here. Follow the
            # ordinary path instead, which also reuses an existing ordinary transcript.
            audio.unlink()
            workspace = private / "alternative"
            workspace.mkdir()
            result = transcribe_drive(
                credential, file_id, workspace, output_format=output_format, elicitation_handler=elicitation_handler,
                binary_transfer=binary_transfer, publish_callback=publish_callback, before_inference=before_inference,
                inference_refused=inference_refused, authorization_check=authorization_check,
                model=model, detail=detail, refusals=tuple(refused), **hints)
            return {"provider_refusals": refusal_records(refused), **result, "requested_model": requested_model}
        # Otherwise keep the chosen destination: a later ordinary request then
        # reuses this transcript instead of creating a second one.
    if not result.get("ok"):
        return result
    if authorization_check is not None:
        authorization_check()
    data = Path(result["transcript"]).read_bytes()
    draft = PublicationDraft(
        source=source, source_sha=source_sha, desired=desired, selected=selected,
        old_sha=hashlib.sha256(old_data).hexdigest() if old_data is not None else None,
        data=data, output_format=output_format, model=result.get("model"),
        previous_model=previous_model, replace_existing=replace_existing,
    )
    result = publish_callback(drive, draft) if publish_callback is not None else publish_prepared(drive, draft)
    if refused:
        result = {**result, "requested_model": requested_model, "provider_refusals": refusal_records(refused)}
    return result
