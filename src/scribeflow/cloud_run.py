"""Small Cloud Run Jobs API client; no database or polling server needed."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal


_FILE_ID = re.compile(r"[A-Za-z0-9_-]{20,}")
_GOOGLE_ID = re.compile(r"[a-z][a-z0-9-]{2,62}")
_REGION = re.compile(r"[a-z]+-[a-z]+[0-9]+")
_LANGUAGE = re.compile(r"(?:[a-z]{2,3}|zh-(?:cn|tw|hk))")


def normalize_output_format(value: str) -> str:
    if value not in ("txt", "md"):
        raise ValueError("output_format must be 'txt' or 'md'")
    return value


def normalize_language(language: str) -> str:
    """Use 'auto' to omit language hints; allow an explicit input language."""
    if not isinstance(language, str) or not (
        language == "auto" or _LANGUAGE.fullmatch(language)
    ):
        raise ValueError("language must be 'auto' or a lowercase ISO language code")
    return language


def normalize_transcription_model(model: str = "", prompt: str = "") -> str:
    from .gemini_transcribe import MODEL as GEMINI_MODEL
    if model not in ("", "gpt-transcribe", GEMINI_MODEL):
        raise ValueError("Select gpt-transcribe or gemini-3.5-transcribe")
    if model == GEMINI_MODEL and prompt:
        raise ValueError("Use keywords rather than prompt for Gemini transcription")
    return model


TranscriptionDetail = Literal["plain", "speakers", "words", "speakers_and_words"]
DETAIL_CHOICES = ("plain", "speakers", "words", "speakers_and_words")


def normalize_transcription_detail(model: str, detail: str = "plain") -> str:
    from .gemini_transcribe import MODEL as GEMINI_MODEL
    if detail not in DETAIL_CHOICES:
        raise ValueError("Select plain, speakers, words, or speakers_and_words")
    if detail != "plain" and model != GEMINI_MODEL:
        raise ValueError("Speaker labels and word timestamps currently require explicit Gemini model selection")
    return detail


def transcription_variant(model: str, detail: str = "plain") -> str:
    from .gemini_transcribe import MODEL as GEMINI_MODEL
    normalize_transcription_detail(model, detail)
    if model != GEMINI_MODEL:
        return ""
    return f" ({model})" if detail == "plain" else f" ({model}, {detail})"


def normalize_transcription_context(
    keywords: list[str] | tuple[str, ...] | None = None,
    prompt: str = "",
) -> tuple[tuple[str, ...], str]:
    """Validate optional literal vocabulary and brief factual recording context."""
    if keywords is None:
        keywords = ()
    if not isinstance(keywords, (list, tuple)) or len(keywords) > 20:
        raise ValueError("At most 20 transcription keywords are allowed")
    normalized = []
    for term in keywords:
        if not isinstance(term, str):
            raise ValueError("Transcription keywords must be strings")
        term = term.strip()
        if not term or len(term) > 80 or any(ord(ch) < 32 or ch in "<>" for ch in term):
            raise ValueError("Each keyword must be a single nonempty term (up to 80 characters)")
        normalized.append(term)
    if not isinstance(prompt, str):
        raise ValueError("Transcription prompt must be text")
    prompt = prompt.strip()
    if len(prompt) > 500 or any(ord(ch) < 32 for ch in prompt):
        raise ValueError("Transcription context must be one line (up to 500 characters)")
    return tuple(normalized), prompt


@dataclass(frozen=True)
class CloudRunTarget:
    project: str
    region: str
    job: str

    def __post_init__(self) -> None:
        if not _GOOGLE_ID.fullmatch(self.project):
            raise ValueError("Invalid Google Cloud project ID")
        if not _REGION.fullmatch(self.region):
            raise ValueError("Invalid Google Cloud region")
        if not _GOOGLE_ID.fullmatch(self.job):
            raise ValueError("Invalid Cloud Run job name")

    @property
    def resource(self) -> str:
        return f"projects/{self.project}/locations/{self.region}/jobs/{self.job}"

    @property
    def operation_prefix(self) -> str:
        return f"projects/{self.project}/locations/{self.region}/operations/"


class CloudRunJobs:
    def __init__(
        self, target: CloudRunTarget, session: Any = None,
    ):
        self.target = target
        if session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession
            credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
            session = AuthorizedSession(credentials)
        self.session = session

    def _call(self, verb: str, resource: str, *, payload: dict | None = None) -> dict:
        url = "https://run.googleapis.com/v2/" + resource
        response = self.session.request(verb, url, json=payload, timeout=20)
        response.raise_for_status()
        return response.json()

    def start(
        self, file_id: str, keywords: list[str] | tuple[str, ...] | None = None,
        prompt: str = "", language: str = "auto", *, owner: str, drive_envelope: str,
        replace_existing: bool = False, transcript_file_id: str = "",
        output_format: str = "txt", model: str = "", detail: str = "plain", reuse_only: bool = False,
    ) -> dict:
        """Queue one job with optional vocabulary/context; no audio in gateway."""
        if not _FILE_ID.fullmatch(file_id):
            raise ValueError("A valid Google Drive file ID is required")
        if not owner or not drive_envelope:
            raise ValueError("A connected Google account is required")
        if type(reuse_only) is not bool or (reuse_only and (replace_existing or transcript_file_id)):
            raise ValueError("Reuse-only requests cannot replace transcripts")
        terms, context = normalize_transcription_context(keywords, prompt)
        language = normalize_language(language)
        output_format = normalize_output_format(output_format)
        model = normalize_transcription_model(model, context)
        detail = normalize_transcription_detail(model, detail)
        variables = [{"name": "SCRIBEFLOW_SOURCE_FILE_ID", "value": file_id}]
        if reuse_only:
            variables.append({"name": "SCRIBEFLOW_REUSE_ONLY", "value": "true"})
        if model:
            variables.append({"name": "SCRIBEFLOW_REQUEST_MODEL", "value": model})
        if detail != "plain":
            variables.append({"name": "SCRIBEFLOW_REQUEST_DETAIL", "value": detail})
        if terms:
            variables.append({
                "name": "SCRIBEFLOW_KEYWORDS_JSON",
                "value": json.dumps(terms, ensure_ascii=False),
            })
        if context:
            variables.append({"name": "SCRIBEFLOW_PROMPT", "value": context})
        if language != "auto":
            variables.append({"name": "SCRIBEFLOW_LANGUAGE", "value": language})
        if output_format != "txt":
            variables.append({"name": "SCRIBEFLOW_OUTPUT_FORMAT", "value": output_format})
        if replace_existing:
            variables.append({"name": "SCRIBEFLOW_REPLACE_EXISTING", "value": "true"})
        if transcript_file_id:
            if not replace_existing or not _FILE_ID.fullmatch(transcript_file_id):
                raise ValueError("A valid replacement transcript ID requires replacement mode")
            variables.append({"name": "SCRIBEFLOW_TRANSCRIPT_FILE_ID", "value": transcript_file_id})
        from .linked_drive import JOB_TIMEOUT_SECONDS

        variables.extend([
            {"name": "SCRIBEFLOW_LINKED_DRIVE_ENVELOPE", "value": drive_envelope},
            {"name": "SCRIBEFLOW_REQUEST_OWNER", "value": owner},
        ])
        overrides = {"containerOverrides": [{"env": variables}], "taskCount": 1,
                     "timeout": f"{JOB_TIMEOUT_SECONDS}s"}
        operation = self._call("POST", self.target.resource + ":run", payload={"overrides": overrides})
        name = operation.get("name", "")
        if not name.startswith(self.target.operation_prefix):
            raise RuntimeError("Unexpected Cloud Run operation name")
        return {"status": "submitted", "operation": name}

    def status(self, operation_name: str) -> dict:
        """Inspect an existing execution; do not resubmit or incur API costs."""
        target = self.target
        if not (operation_name.startswith(target.operation_prefix)
                and re.fullmatch(r"[A-Za-z0-9_-]+", operation_name[len(target.operation_prefix):])):
            raise ValueError("Operation is not in the configured Cloud Run project and region")
        operation = self._call("GET", operation_name)
        if not operation.get("done"):
            return {"status": "running", "operation": operation_name}
        if operation.get("error"):
            result = {"status": "failed", "operation": operation_name}
            execution_name = operation.get("metadata", {}).get("name", "")
            if execution_name.startswith(target.resource + "/executions/"):
                result["execution"] = execution_name
            return result
        execution_name = operation.get("response", {}).get("name", "")
        if not execution_name.startswith(target.resource + "/executions/"):
            raise RuntimeError("Unexpected Cloud Run execution name")
        execution = self._call("GET", execution_name)
        if execution.get("failedCount") or execution.get("cancelledCount"):
            state = "failed"
        elif execution.get("completionTime") and execution.get("succeededCount", 0) >= 1:
            state = "completed"
        else:
            state = "running"
        result = {"status": state, "operation": operation_name, "execution": execution_name}
        # Console logs require the user's normal Google Cloud permissions.
        if execution.get("logUri"):
            result["logs_url"] = execution["logUri"]
        return result
