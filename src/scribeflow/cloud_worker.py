"""One-shot Cloud Run Job entrypoint for an explicitly selected Drive audio."""

from __future__ import annotations

import json
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path

from .cloud_run import normalize_language, normalize_output_format, normalize_transcription_context, normalize_transcription_model, normalize_transcription_detail
from .cloud_publication import PENDING_RESULTS, CloudPublicationStore, publish_with_checkpoint
from .cloud_storage import check_source_capacity, job_workspace
from .drive_mcp import DriveApprovalRequired, DriveMCPError, DriveMCP
from .drive_transcription import DriveTranscriptionError, transcribe_drive
from .drive_transfer import WorkspaceTransfer
from .linked_drive import DriveCredential
from .pipeline import NoSpeechDetectedError
from .models import ProvidersUnavailable, configured_model, model_spec
from .gemini_transcribe import GeminiTranscriptionError
from .cloud_grant import GrantCheckpoint, ConnectionRevoked, ConnectionCheckFailed, denial_key, valid_grant_key


@contextmanager
def _job_authorization(credential, owner):
    key = getattr(credential, "connection_grant", "")
    if not valid_grant_key(key) or not owner or credential.owner != owner:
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
    reuse_mode = os.environ.get("SCRIBEFLOW_REUSE_ONLY", "false")
    if reuse_mode not in ("true", "false") or (reuse_mode == "true" and (replace_existing or transcript_file_id)):
        raise ValueError("Invalid reuse-only request")
    reuse_only = reuse_mode == "true"
    output_format = normalize_output_format(os.environ.get("SCRIBEFLOW_OUTPUT_FORMAT", "txt"))

    if not re.fullmatch(r"[A-Za-z0-9_-]{20,}", file_id):
        raise ValueError("SCRIBEFLOW_SOURCE_FILE_ID must be a Google Drive file ID")
    model = normalize_transcription_model(os.environ.get("SCRIBEFLOW_REQUEST_MODEL", ""), prompt, keywords=keywords, language=language)
    detail = normalize_transcription_detail(model or configured_model(), os.environ.get("SCRIBEFLOW_REQUEST_DETAIL", "plain"))
    if not reuse_only and model_spec(model).provider == "OpenAI" and not os.environ.get("OPENAI_API_KEY"):
        raise ValueError("OPENAI_API_KEY is not configured")
    if not envelope or not os.environ.get("SCRIBEFLOW_REQUEST_OWNER"):
        raise ValueError("A connected Google account is required for a transcription job")

    credential = DriveCredential.open(envelope, file_id)
    with _job_authorization(credential, os.environ["SCRIBEFLOW_REQUEST_OWNER"]) as authorization_check, job_workspace() as private:
        previous_cache = os.environ.get("SCRIBEFLOW_CACHE_DIR")
        os.environ["SCRIBEFLOW_CACHE_DIR"] = str(private / "cache")
        try:
            execution = _execution_resource()
            publication = {}
            if execution:
                from .cloud_dedup import FirestoreJobClaims
                owner = credential.owner
                store = CloudPublicationStore(
                    FirestoreJobClaims(os.environ["GOOGLE_CLOUD_PROJECT"], authorization_check.session),
                    connection_grant=credential.connection_grant, authorization_check=authorization_check,
                )
                publication = {"publish_callback": lambda drive, draft: publish_with_checkpoint(store, execution, owner, drive, draft),
                               "before_inference": lambda output_format: store.begin(execution, owner, output_format),
                               "inference_refused": lambda: store.discard_unused(execution, owner)}
            publication["authorization_check"] = authorization_check
            publication["binary_transfer"] = WorkspaceTransfer(
                capacity_check=lambda size: check_source_capacity(private, size))
            return transcribe_drive(
                credential, file_id, private,
                keywords=keywords, prompt=prompt, language=language,
                replace_existing=replace_existing, transcript_file_id=transcript_file_id,
                output_format=output_format,
                **({"model": model} if model else {}),
                **({"detail": detail} if detail != "plain" else {}), **publication,
                **({"reuse_only": True} if reuse_only else {}),
            )
        finally:
            if previous_cache is None:
                os.environ.pop("SCRIBEFLOW_CACHE_DIR", None)
            else:
                os.environ["SCRIBEFLOW_CACHE_DIR"] = previous_cache


def _result_summary(result: dict) -> dict:
    summary = {"result": result.get("status") or "unknown",
               "output_format": result.get("output_format") or os.environ.get("SCRIBEFLOW_OUTPUT_FORMAT", "txt")}
    if os.environ.get("SCRIBEFLOW_REUSE_ONLY") == "true":
        summary["reuse_only"] = True
    for field in ("model", "requested_model", "detail", "upgrade_candidate_model", "previous_model", "error_code", "provider_refusals"):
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


def _connection_binding() -> str:
    """Read before the job starts: the envelope is not reopenable near token expiry."""
    try:
        return denial_key(DriveCredential.open(os.environ["SCRIBEFLOW_LINKED_DRIVE_ENVELOPE"],
                                               os.environ["SCRIBEFLOW_SOURCE_FILE_ID"].strip()).connection_grant)
    except Exception:
        return ""  # run_job reports the actual failure; that receipt names no file.


def _publish_result(summary: dict, connection: str = "") -> None:
    resource = _execution_resource()
    if resource is None:
        return
    from google.auth import default
    from google.auth.transport.requests import AuthorizedSession
    from .cloud_dedup import FirestoreJobClaims

    credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as session:
        FirestoreJobClaims(os.environ["GOOGLE_CLOUD_PROJECT"], session).write_result(
            resource, os.environ.get("SCRIBEFLOW_REQUEST_OWNER", ""), summary, connection=connection,
        )


def main() -> int:
    connection = _connection_binding()
    try:
        result = run_job()
    except Exception as exc:
        # Return stable error codes, never raw exception messages or credentials.
        if isinstance(exc, (DriveTranscriptionError, GeminiTranscriptionError, ProvidersUnavailable)):
            code = exc.code
        elif isinstance(exc, NoSpeechDetectedError):
            code = "no_speech"
        elif isinstance(exc, (ConnectionRevoked, ConnectionCheckFailed)):
            code = exc.code
        elif isinstance(exc, PermissionError):
            code = "permission_denied"
        elif isinstance(exc, DriveApprovalRequired):
            code = "google_approval_required"
        elif isinstance(exc, DriveMCPError):
            # Separate a broken CLI release, a failed file transfer and an MCP failure.
            code = {"workspace_cli_unavailable": "google_workspace_cli_unavailable",
                    "workspace_cli_transfer_error": "google_workspace_cli_error",
                    "download_integrity_error": "google_workspace_cli_error",
                    "scratch_capacity": "cloud_scratch_capacity"}.get(exc.reason, "google_mcp_error")
        else:
            code = type(exc).__name__
        result = {"ok": False, "status": "failed", "error_code": code}
        if isinstance(exc, ProvidersUnavailable):
            result["provider_refusals"] = exc.refusals
    summary = _result_summary(result)
    try:
        _publish_result(summary, connection)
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
