"""Fail-closed, cross-instance protection against duplicate paid Cloud Run Jobs.

A claim is scoped to a Google Drive file ID (not its filename or keywords).
We reuse the gateway's existing Firestore database and authorized session.
Firestore stores the hashed file ID, operation, timestamps, and the requesting
profile ID. The claim contains no OAuth credentials.

Firestore's atomic createDocument and updateTime preconditions provide safe
claim/retry races even across distinct Cloud Run gateway instances.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .cloud_run import (
    _FILE_ID, CloudRunJobs, normalize_language, normalize_output_format,
    normalize_transcription_context, normalize_transcription_model, normalize_transcription_detail,
)

COLLECTION = "scribeflow_job_claims"
logger = logging.getLogger(__name__)
_PUBLISHED_RESULTS = {"created", "replaced", "upgraded", "skipped_existing"}
# A Cloud Run task times out after 45 minutes; an unknown submission must not be
# retried automatically, including after this safety window.
UNKNOWN_SUBMISSION_RETRY_SECONDS = 2 * 60 * 60
CLAIM_RETENTION_DAYS = 7


def _unexpired_receipt(fields: dict, now: float | None = None) -> bool:
    """TTL deletion is asynchronous; never return an expired stored result."""
    try:
        expiry = datetime.fromisoformat(fields["expires_at"]["timestampValue"].replace("Z", "+00:00"))
        return expiry.tzinfo is not None and expiry.timestamp() > (time.time() if now is None else now)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False


def _starting_document(now: int, owner: str = "", output_format: str = "txt") -> dict:
    # The retention period is much longer than the Cloud Run task's 45-minute limit.
    expires = (
        datetime.fromtimestamp(now, tz=timezone.utc)
        + timedelta(days=CLAIM_RETENTION_DAYS)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {"fields": {
        "started_at": {"integerValue": str(now)},
        "operation": {"stringValue": ""},
        "owner": {"stringValue": owner},
        "output_format": {"stringValue": output_format},
        "expires_at": {"timestampValue": expires},
    }}


def _recorded_operation(document: dict) -> str:
    return document.get("fields", {}).get("operation", {}).get("stringValue", "")


DATABASE = "scribeflow-oauth"


class FirestoreJobClaims:
    """Small Firestore REST adapter, using existing google-auth credentials."""

    def __init__(
        self, project: str, session: Any,
    ) -> None:
        self.session = session
        self.documents_name = f"projects/{project}/databases/{DATABASE}/documents"
        self.documents_url = "https://firestore.googleapis.com/v1/" + self.documents_name
        self.collection_url = f"{self.documents_url}/{COLLECTION}"

    def _document_url(self, key: str) -> str:
        return self.collection_url + "/" + key

    def create(self, key: str, now: int, *, owner: str = "", output_format: str = "txt") -> dict | None:
        response = self.session.request(
            "POST", self.collection_url,
            params={"documentId": key}, json=_starting_document(now, owner, output_format),
            timeout=20,
        )
        if response.status_code == 409:  # atomic already-exists conflict
            return None
        response.raise_for_status()  # fail closed; no paid job
        return response.json()

    def read(self, key: str) -> dict | None:
        response = self.session.request(
            "GET", self._document_url(key), timeout=20,
        )
        if response.status_code == 404:  # a competing writer removed the claim
            return None
        response.raise_for_status()
        return response.json()

    def reset(self, key: str, previous: dict, now: int, *, owner: str = "", output_format: str = "txt") -> dict | None:
        """Compare-and-swap a terminal or explicitly retried stale claim."""
        return self.replace_if_current(key, previous, _starting_document(now, owner, output_format)["fields"])

    def _conditional_write(self, key: str, previous: dict, fields: dict | None) -> dict | None:
        # Use the official commit API with a JSON precondition, avoiding
        # timestamp query-string transcoding in the REST adapter.
        # The same exact server version is required for every conditional write.
        name = self.documents_name + "/" + COLLECTION + "/" + key
        version = previous["updateTime"]
        if not isinstance(version, str) or not version:
            raise ValueError("Missing Firestore document version")
        write = ({"update": {"name": name, "fields": fields}} if fields is not None else {"delete": name})
        write["currentDocument"] = {"updateTime": version}
        response = self.session.request("POST", self.documents_url + ":commit",
                                        json={"writes": [write]}, timeout=20)
        if response.status_code in (404, 409, 412):
            return None
        if response.status_code == 400:
            error = response.json().get("error", {})
            if isinstance(error, dict) and error.get("status") == "FAILED_PRECONDITION":
                return None
        response.raise_for_status()
        writes = response.json().get("writeResults")
        if not isinstance(writes, list) or len(writes) != 1 or not isinstance(writes[0], dict):
            raise ValueError("Missing Firestore write result")
        return writes[0]

    def replace_if_current(self, key: str, previous: dict, fields: dict) -> dict | None:
        """Replace exactly one document and return the committed version."""
        written = self._conditional_write(key, previous, fields)
        if written is None:
            return None
        version = written.get("updateTime")
        if not isinstance(version, str) or not version:
            raise ValueError("Missing committed Firestore document version")
        return {"fields": fields, "updateTime": version}

    def delete(self, key: str, claim: dict) -> bool:
        """Release only the exact claim version; never delete a newer owner."""
        return self._conditional_write(key, claim, None) is not None

    def publish(self, key: str, claim: dict, operation: str) -> None:
        """Save the Cloud Run operation using the exact claimed version."""
        fields = {**claim["fields"], "operation": {"stringValue": operation}}
        if self.replace_if_current(key, claim, fields) is None:
            raise RuntimeError("Firestore claim changed before the operation was recorded")

    @staticmethod
    def _result_key(execution: str) -> str:
        return "result_" + hashlib.sha256(execution.encode()).hexdigest()

    @staticmethod
    def _pending_key(execution: str) -> str:
        return "draft_" + hashlib.sha256(execution.encode()).hexdigest()

    def read_pending(self, execution: str) -> dict | None:
        return self.read(self._pending_key(execution))

    def write_result(self, execution: str, owner: str, result: dict, *, connection: str = "") -> None:
        """One small receipt per execution, governed by the native Firestore TTL."""
        from .cloud_publication import CONNECTION_FIELD

        fields = _starting_document(int(time.time()), owner)["fields"]
        # Lets revocation of the originating connection delete this receipt.
        binding = {CONNECTION_FIELD: {"stringValue": connection}} if connection else {}
        response = self.session.request(
            "PATCH", self._document_url(self._result_key(execution)),
            json={"fields": {**binding, "owner": fields["owner"], "expires_at": fields["expires_at"],
                             "result": {"stringValue": json.dumps(result, ensure_ascii=False)}}},
            timeout=20,
        )
        response.raise_for_status()

    def read_result(self, execution: str) -> tuple[str, dict] | None:
        document = self.read(self._result_key(execution))
        if not document:
            return None
        fields = document["fields"]
        if not _unexpired_receipt(fields):
            return None
        return fields["owner"]["stringValue"], json.loads(fields["result"]["stringValue"])

    def owns_operation(self, owner: str, operation: str) -> bool:
        if not operation:
            return False
        response = self.session.request(
            "POST", self.documents_url + ":runQuery", timeout=20,
            json={"structuredQuery": {
                "from": [{"collectionId": COLLECTION}],
                "select": {"fields": [{"fieldPath": "owner"}, {"fieldPath": "expires_at"}]},
                "where": {"fieldFilter": {
                    "field": {"fieldPath": "operation"}, "op": "EQUAL",
                    "value": {"stringValue": operation},
                }},
                "limit": 1,
            }},
        )
        response.raise_for_status()
        return any(
            result.get("document", {}).get("fields", {}).get("owner", {}).get("stringValue") == owner
            and _unexpired_receipt(result.get("document", {}).get("fields", {}))
            for result in response.json()
        )


class DeduplicatingCloudRunJobs:
    """Serialize active jobs; successful requests recheck the actual Drive state.

    Ambiguous Cloud Run request errors deliberately leave a reservation behind
    instead of issuing a second possibly billable request.
    """

    def __init__(
        self, backend: CloudRunJobs, claims: FirestoreJobClaims,
        clock: Any = time.time,
    ) -> None:
        self.backend = backend
        self.claims = claims
        self.clock = clock

    def status(self, operation: str, *, owner: str) -> dict:
        if not owner:
            raise PermissionError("A connected Google account is required")
        known_owner = self.claims.owns_operation(owner, operation)
        return self._with_result(self.backend.status(operation), owner=owner, require_receipt=not known_owner)

    def _publication_document(self, state: dict, receipt=None) -> dict | None:
        execution = state.get("execution")
        if (not execution or state.get("status") not in ("completed", "failed")
                or (receipt and receipt[1].get("result") in _PUBLISHED_RESULTS)):
            return None
        return self.claims.read_pending(execution)

    @staticmethod
    def _publication_summary(document: dict, owner: str) -> dict | None:
        from .cloud_publication import pending_result, pending_state

        fields = document["fields"]
        if fields.get("owner", {}).get("stringValue") != owner:
            return None
        state = pending_state(document)
        if state == "done":
            saved = json.loads(fields["result"]["stringValue"])
            result = {k: saved[k] for k in ("output_format", "model", "requested_model", "detail", "previous_model", "transcript_file_id") if k in saved}
            result.update(result=saved["status"], transcript_url=saved.get("url"))
            return result
        summary = pending_result(state, fields.get("output_format", {}).get("stringValue"))
        summary["result"] = summary.pop("status")
        summary.pop("ok", None)
        return summary

    def _with_result(self, state: dict, *, owner: str, require_receipt: bool = False) -> dict:
        result = dict(state)
        execution = result.pop("execution", None)
        receipt = None
        if execution and result.get("status") in ("completed", "failed"):
            try:
                receipt = self.claims.read_result(execution)
            except Exception as exc:
                logger.warning("Result receipt unavailable (%s)", type(exc).__name__)
        publication = None
        try:
            document = self._publication_document(state, receipt)
            if document:
                publication = self._publication_summary(document, owner)
        except Exception as exc:
            logger.warning("Publication receipt unavailable (%s)", type(exc).__name__)
        if require_receipt and publication is None and (receipt is None or receipt[0] != owner):
            raise PermissionError("This operation does not belong to the connected account")
        if receipt is not None and receipt[0] == owner:
            result.update(receipt[1])
        elif execution and result.get("status") in ("completed", "failed"):
            result["result_available"] = False
        if publication:
            if (result.get("result") != publication.get("result")
                    and not (publication.get("result") == "publication_inference_unconfirmed"
                             and result.get("result") == "failed")):
                result.pop("error_code", None)
            result.update(publication)
            result.pop("result_available", None)
            if publication.get("result") in _PUBLISHED_RESULTS:
                result["status"] = "completed"
                result.pop("error_code", None)
                result.pop("publication_recovery_only", None)
        from .cloud_publication import PENDING_RESULTS
        if result.get("result") in PENDING_RESULTS:
            result["status"] = result["result"]
            result["publication_recovery_only"] = True
        return result

    def _submit(
        self, key: str, claim: dict, file_id: str,
        keywords: tuple[str, ...], prompt: str, language: str, replace_existing: bool,
        drive_envelope: str, transcript_file_id: str = "", output_format: str = "txt",
        model: str = "", detail: str = "plain", reuse_only: bool = False,
    ) -> dict:
        # If Cloud Run accepted this request but its response was lost, the
        # claim stays pending. This is intentionally not auto-retried.
        result = self.backend.start(
            file_id, keywords=keywords, prompt=prompt, language=language,
            replace_existing=replace_existing,
            **({"model": model} if model else {}),
            **({"detail": detail} if detail != "plain" else {}),
            **({"reuse_only": True} if reuse_only else {}),
            **({"output_format": output_format} if output_format != "txt" else {}),
            **({"transcript_file_id": transcript_file_id} if transcript_file_id else {}),
            drive_envelope=drive_envelope, owner=claim["fields"]["owner"]["stringValue"],
        )
        try:
            self.claims.publish(key, claim, result["operation"])
        except Exception:
            result["warning"] = (
                "Job started but its duplicate-protection record could not be confirmed. "
                "Status may be unavailable until the result is recorded. Do not submit again."
            )
        return result

    def start(
        self, file_id: str, keywords: list[str] | tuple[str, ...] | None = None,
        prompt: str = "", retry: bool = False, language: str = "auto",
        *, owner: str, drive_envelope: str, replace_existing: bool = False,
        transcript_file_id: str = "", output_format: str = "txt", model: str = "", detail: str = "plain", reuse_only: bool = False,
    ) -> dict:
        if not isinstance(file_id, str) or not _FILE_ID.fullmatch(file_id):
            raise ValueError("A valid Google Drive file ID is required")
        if not owner or not drive_envelope:
            raise ValueError("A connected Google account is required")
        normalized, prompt = normalize_transcription_context(keywords, prompt)
        language = normalize_language(language)
        output_format = normalize_output_format(output_format)
        model = normalize_transcription_model(model, prompt, keywords=normalized, language=language)
        detail = normalize_transcription_detail(model, detail)
        if not isinstance(retry, bool):
            raise ValueError("retry must be a boolean")
        if type(reuse_only) is not bool or (reuse_only and (replace_existing or transcript_file_id)):
            raise ValueError("Reuse-only requests cannot replace transcripts")
        def submit(claim: dict) -> dict:
            return self._submit(
                key, claim, file_id, normalized, prompt, language, replace_existing, drive_envelope,
                transcript_file_id, output_format, model, detail, reuse_only,
            )

        key = hashlib.sha256(file_id.encode("utf-8")).hexdigest()
        ownership = {"owner": owner, "output_format": output_format}
        for _ in range(4):
            now = int(self.clock())
            claim = self.claims.create(key, now, **ownership)
            if claim is not None:
                return submit(claim)

            existing = self.claims.read(key)
            if existing is None:
                continue  # raced a removal; attempt the atomic create again

            try:
                age = now - int(existing["fields"]["started_at"]["integerValue"])
            except (KeyError, TypeError, ValueError):
                age = 0  # invalid data fails closed
            # TTL is asynchronous; an expired reservation can no longer own a
            # running 45-minute job. Do not block a new request while TTL catches up.
            if age >= CLAIM_RETENTION_DAYS * 86400:
                claim = self.claims.reset(key, existing, now, **ownership)
                if claim is not None:
                    return submit(claim)
                continue
            operation = _recorded_operation(existing)
            visible_operation = (
                {"operation": operation}
                if existing["fields"].get("owner", {}).get("stringValue") == owner
                else {}
            )
            if operation:
                try:
                    current = self.backend.status(operation)
                except Exception:
                    # An operation may eventually expire from the Cloud Run API.
                    # A deliberate retry after the safety window is possible,
                    # but never automatically triggered.
                    if retry and age >= UNKNOWN_SUBMISSION_RETRY_SECONDS:
                        claim = self.claims.reset(key, existing, now, **ownership)
                        if claim is not None:
                            return submit(claim)
                        continue
                    return {
                        "status": "operation_unavailable",
                        **visible_operation,
                        "duplicate": True,
                        "retry_requires_confirmation": True,
                    }
                state = current.get("status")
                if state in ("completed", "failed") and current.get("execution"):
                    from .cloud_publication import PENDING_RESULTS, pending_state

                    # Even an explicit inference retry must not discard an
                    # unpublished paid result. Read failures also fail closed.
                    receipt = self.claims.read_result(current["execution"])
                    draft = self._publication_document(current, receipt)
                    draft_state = pending_state(draft)
                    receipt_pending = bool(receipt and receipt[1].get("result") in PENDING_RESULTS)
                    if draft_state not in (None, "done") or (receipt_pending and draft_state != "done"):
                        details = self._publication_summary(draft, owner) if draft else None
                        return {"status": (details or {}).get("result", "publication_recovery_required"),
                                **visible_operation, "duplicate": True, "publication_recovery_only": True}
                # A completed receipt is not the current Drive/model state.
                # Recheck in the worker using its configured model and the
                # actual transcript, without allowing concurrent paid jobs.
                if state == "completed" or (state == "failed" and retry):
                    claim = self.claims.reset(key, existing, now, **ownership)
                    if claim is not None:
                        return submit(claim)
                    continue
                details = {}
                if visible_operation:
                    enriched = self._with_result(current, owner=owner)
                    details = {name: value for name, value in enriched.items() if name not in ("status", "operation", "logs_url")}
                    recorded_format = details.get("output_format") or existing["fields"].get("output_format", {}).get("stringValue")
                    if recorded_format and recorded_format != output_format:
                        details.update(output_format=recorded_format, requested_output_format=output_format)
                return {
                    "status": (
                        "previous_failed" if state == "failed"
                        else "already_running"
                    ),
                    **visible_operation,
                    **details,
                    "duplicate": True,
                }

            # A previous request may have launched a job but lost the response
            # before publishing the operation. Never auto-release this claim.
            if retry and age >= UNKNOWN_SUBMISSION_RETRY_SECONDS:
                claim = self.claims.reset(key, existing, now, **ownership)
                if claim is not None:
                    return submit(claim)
                continue
            return {
                "status": (
                    "submission_unconfirmed"
                    if age >= UNKNOWN_SUBMISSION_RETRY_SECONDS
                    else "already_submitting"
                ),
                "duplicate": True,
                "retry_requires_confirmation": True,
            }

        # High contention is safer to reject than to start another paid job.
        return {"status": "already_submitting", "duplicate": True}
