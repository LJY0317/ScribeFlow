"""One-shot Cloud Run Job entrypoint for an explicitly selected Drive audio."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .cloud_run import normalize_language, normalize_output_format, normalize_transcription_context, normalize_transcription_model, normalize_transcription_detail
from .cloud_publication import PENDING_RESULTS, CloudPublicationStore, publish_with_checkpoint
from .cloud_storage import job_workspace
from .cloud_transfer import CloudWorkspaceTransfer, configured_native_profiles
from .drive_mcp import DriveApprovalRequired, DriveDownloadTooLarge, DriveMCPError, DriveMCP
from .drive_transcription import DriveTranscriptionError, transcribe_drive
from .linked_drive import DriveCredential
from .pipeline import NoSpeechDetectedError
from .engine import configured_model, model_provider
from .gemini_transcribe import GeminiTranscriptionError
from .cloud_grant import GrantCheckpoint, ConnectionRevoked, ConnectionCheckFailed


@contextmanager
def _job_authorization(credential, owner):
    # Strict by default. Only the operator-controlled, temporary migration
    # setting permits old envelopes; bound envelopes are checked in both modes.
    mode = os.environ.get("SCRIBEFLOW_JOB_GRANT_MODE", "required")
    if mode not in {"required", "transition"}:
        raise ConnectionCheckFailed("Invalid job authorization mode")
    key = getattr(credential, "connection_grant", "")
    if key == "":
        if not os.environ.get("CLOUD_RUN_JOB"):
            yield None
            return
        if mode != "transition":
            raise ConnectionCheckFailed("Production job lacks a verified connection binding")
        raw = os.environ.get("SCRIBEFLOW_JOB_GRANT_TRANSITION_UNTIL", "")
        if not re.fullmatch(r"[0-9]{1,12}", raw):
            raise ConnectionCheckFailed("Missing job grant transition deadline")
        deadline = int(raw)
        def check_transition():
            remaining = deadline - time.time()
            if not 0 < remaining <= 1800:
                raise ConnectionCheckFailed("Job grant transition window has ended")
        check_transition()
        # Even an already running legacy execution stops at its next operation
        # checkpoint after the bounded window. It has no per-grant identifier.
        yield check_transition
        return
    if not isinstance(key, str) or credential.owner != owner:
        raise ConnectionCheckFailed("Job owner does not match the original connection")
    from google.auth import default
    from google.auth.transport.requests import AuthorizedSession
    credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as session:
        check = GrantCheckpoint(os.environ["GOOGLE_CLOUD_PROJECT"], session, key)
        check()
        yield check


def run_job() -> dict:
    """Run one transcription; credentials are injected at deployment time."""
    file_id = os.environ.get("SCRIBEFLOW_SOURCE_FILE_ID", "").strip()
    envelope = os.environ.get("SCRIBEFLOW_LINKED_DRIVE_ENVELOPE", "")
    keywords, prompt = normalize_transcription_context(
        json.loads(os.environ.get("SCRIBEFLOW_KEYWORDS_JSON") or "[]"),
        os.environ.get("SCRIBEFLOW_PROMPT", ""),
    )
    language = normalize_language(os.environ.get("SCRIBEFLOW_LANGUAGE", "auto"))
    replace_existing = os.environ.get("SCRIBEFLOW_REPLACE_EXISTING") == "true"
    transcript_file_id = os.environ.get("SCRIBEFLOW_TRANSCRIPT_FILE_ID", "").strip()
    output_format = normalize_output_format(os.environ.get("SCRIBEFLOW_OUTPUT_FORMAT", "txt"))

    if not re.fullmatch(r"[A-Za-z0-9_-]{20,}", file_id):
        raise ValueError("SCRIBEFLOW_SOURCE_FILE_ID must be a Google Drive file ID")
    model = normalize_transcription_model(os.environ.get("SCRIBEFLOW_REQUEST_MODEL", ""), prompt)
    detail = normalize_transcription_detail(model or configured_model(), os.environ.get("SCRIBEFLOW_REQUEST_DETAIL", "plain"))
    if model_provider(model or configured_model()) == "OpenAI" and not os.environ.get("OPENAI_API_KEY"):
        raise ValueError("OPENAI_API_KEY is not configured")
    if not envelope or not os.environ.get("SCRIBEFLOW_REQUEST_OWNER"):
        raise ValueError("A connected Google account is required for a transcription job")

    profile = configured_native_profiles().get(os.environ["SCRIBEFLOW_REQUEST_OWNER"])
    credential = DriveCredential.open(envelope, file_id)
    with _job_authorization(credential, os.environ["SCRIBEFLOW_REQUEST_OWNER"]) as authorization_check, job_workspace() as private:
        previous_cache = os.environ.get("SCRIBEFLOW_CACHE_DIR")
        os.environ["SCRIBEFLOW_CACHE_DIR"] = str(private / "cache")
        try:
            publication = {"publish_callback": _checkpoint_publication,
                           "before_inference": _mark_inference} if _execution_resource() else {}
            if authorization_check is not None:
                publication["authorization_check"] = authorization_check
            if profile is not None:
                publication["binary_transfer"] = CloudWorkspaceTransfer(credential, file_id, private, profile)
            return transcribe_drive(
                credential, file_id, private,
                keywords=keywords, prompt=prompt, language=language,
                replace_existing=replace_existing, transcript_file_id=transcript_file_id,
                output_format=output_format,
                **({"model": model} if model else {}),
                **({"detail": detail} if detail != "plain" else {}), **publication,
            )
        finally:
            if previous_cache is None:
                os.environ.pop("SCRIBEFLOW_CACHE_DIR", None)
            else:
                os.environ["SCRIBEFLOW_CACHE_DIR"] = previous_cache


def _result_summary(result: dict) -> dict:
    summary = {"result": result.get("status") or "unknown",
               "output_format": result.get("output_format") or os.environ.get("SCRIBEFLOW_OUTPUT_FORMAT", "txt")}
    for field in ("model", "previous_model", "error_code"):
        if result.get(field):
            summary[field] = result[field]
    file_id = result.get("transcript_file_id")
    if result.get("ok") and file_id and re.fullmatch(r"[A-Za-z0-9_-]{10,}", file_id):
        summary.update(transcript_file_id=file_id, transcript_url=f"https://drive.google.com/file/d/{file_id}/view")
    return summary


def _execution_resource() -> str | None:
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    region = os.environ.get("SCRIBEFLOW_REGION")
    job = os.environ.get("CLOUD_RUN_JOB")
    execution = os.environ.get("CLOUD_RUN_EXECUTION")
    if not all((project, region, job, execution)):
        return None  # Local/manual invocation has no Cloud Run execution resource.
    return f"projects/{project}/locations/{region}/jobs/{job}/executions/{execution}"


def _with_publication_store(action):
    from google.auth import default
    from google.auth.transport.requests import AuthorizedSession
    from .cloud_dedup import FirestoreJobClaims

    credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as session:
        store = CloudPublicationStore(FirestoreJobClaims(os.environ["GOOGLE_CLOUD_PROJECT"], session))
        return action(store, _execution_resource(), os.environ["SCRIBEFLOW_REQUEST_OWNER"])


def _mark_inference(output_format: str) -> None:
    _with_publication_store(lambda store, execution, owner: store.begin(execution, owner, output_format))


def _checkpoint_publication(drive, draft) -> dict:
    try:
        return _with_publication_store(lambda store, execution, owner: publish_with_checkpoint(store, execution, owner, drive, draft))
    except Exception:
        return {"ok": False, "status": "publication_uncertain", "output_format": draft.output_format,
                "error_code": "publication_checkpoint_failed", "publication_recovery_only": True}


def _publish_result(summary: dict) -> None:
    resource = _execution_resource()
    if resource is None:
        return
    from google.auth import default
    from google.auth.transport.requests import AuthorizedSession
    from .cloud_dedup import FirestoreJobClaims

    credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as session:
        FirestoreJobClaims(os.environ["GOOGLE_CLOUD_PROJECT"], session).write_result(
            resource, os.environ.get("SCRIBEFLOW_REQUEST_OWNER", ""), summary,
        )


def main() -> int:
    try:
        result = run_job()
    except Exception as exc:
        # Return stable error codes, never raw exception messages or credentials.
        if isinstance(exc, (DriveTranscriptionError, GeminiTranscriptionError)):
            code = exc.code
        elif isinstance(exc, NoSpeechDetectedError):
            code = "no_speech"
        elif isinstance(exc, (ConnectionRevoked, ConnectionCheckFailed)):
            code = exc.code
        elif isinstance(exc, PermissionError):
            code = "permission_denied"
        elif isinstance(exc, DriveApprovalRequired):
            code = "google_approval_required"
        elif isinstance(exc, DriveDownloadTooLarge):
            code = "google_mcp_size_limit"
        elif isinstance(exc, DriveMCPError):
            code = "google_mcp_error"
        else:
            code = type(exc).__name__
        result = {"ok": False, "status": "failed", "error_code": code}
    summary = _result_summary(result)
    try:
        _publish_result(summary)
    except Exception as exc:
        # A failed receipt write must not turn a published transcript into a failed job.
        print(json.dumps({"result_record_error": type(exc).__name__}), file=sys.stderr)
    print(json.dumps({"ok": bool(result.get("ok")), "status": summary["result"],
                      "error_code": summary.get("error_code")}, ensure_ascii=False))
    # A staged draft has completed the inference stage, not publication. Keep
    # the Cloud Run execution resource available for authenticated recovery.
    return 0 if result.get("ok") or summary["result"] in PENDING_RESULTS else 1


if __name__ == "__main__":
    raise SystemExit(main())
