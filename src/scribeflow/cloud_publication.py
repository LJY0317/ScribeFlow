"""Bounded, encrypted publication continuation in the existing claims database.

The worker may finish transcription before Google requires a human decision.
Store only the completed text and its exact write preconditions, never audio
or credentials. A possibly executed write is reconciled read-only, not repeated.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from datetime import datetime, timezone

from .cloud_grant import ConnectionRevoked, denial_key, valid_grant_key
from .drive_mcp import ApprovalReply, DriveApprovalChallenge, DriveApprovalRequired
from .drive_transcription import DriveTranscriptionError, PublicationDraft, publish_prepared

DRAFT_TTL_SECONDS = 24 * 60 * 60
MAX_DRAFT_BYTES = 500_000  # encrypted/base64 JSON fits one Firestore document
PENDING_RESULTS = {"publication_pending", "publication_uncertain", "publication_in_progress",
                   "publication_expired", "publication_inference_unconfirmed", "publication_revoked"}
CONNECTION_FIELD = "publication_connection"


def _cipher():
    from cryptography.fernet import Fernet
    key = os.environ["SCRIBEFLOW_DRIVE_JOB_KEY"].encode("ascii")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"scribeflow-publication-v2:" + key).digest()))


def _timestamp(seconds):
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def approval_prompt(challenge: DriveApprovalChallenge, execution: str, owner: str, binding: str):
    """Return Google's actual form with a bounded, encrypted continuation."""
    from mcp.types import InputRequiredResult

    result = challenge.result
    requests = result.input_requests or {}
    if (set(requests) != {"approval_choice"} or not result.request_state
            or not challenge.document_version):
        raise ValueError("Unsupported Google approval request")
    request = requests["approval_choice"].model_dump(by_alias=True, exclude_none=True)
    params = request.get("params", {})
    properties = params.get("requestedSchema", {}).get("properties", {})
    choice = properties.get("approval_choice", {})
    values, labels = choice.get("enum", []), choice.get("enumNames", [])
    if (request.get("method") != "elicitation/create" or params.get("mode") != "form"
            or set(properties) != {"approval_choice"} or not values or len(values) != len(labels)
            or not all(isinstance(v, str) and isinstance(label, str) for v, label in zip(values, labels))):
        raise ValueError("Unsupported Google approval schema")
    payload = {"v": 2, "purpose": "google-publication-approval", "execution": execution,
               "owner": owner, "connection": binding, "version": challenge.document_version, "tool": challenge.tool,
               "digest": challenge.argument_digest, "state": result.request_state, "values": values}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    if len(raw) > 32_000:
        raise ValueError("Approval state exceeds the bounded size")
    # No transcript, request arguments, access token, or Google requestState
    # is exposed as plain client-visible state. Reconstruct exact arguments
    # from the authenticated draft and compare their digest before replay.
    return InputRequiredResult(input_requests=requests,
                               request_state=_cipher().encrypt(raw).decode("ascii"))


def approval_reply(state: str, responses, execution: str, owner: str, binding: str) -> tuple[str, ApprovalReply | None]:
    from mcp.types import ElicitResult

    try:
        if not state or len(state) > 48_000:
            raise ValueError
        # Fernet's base64 decoder accepts some trailing noncanonical input.
        # Require one exact encoding before authenticating the ciphertext.
        decoded = base64.b64decode(state, altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(decoded).decode("ascii") != state:
            raise ValueError
        payload = json.loads(_cipher().decrypt(state.encode("ascii"), ttl=DRAFT_TTL_SECONDS))
        if (payload.get("v") != 2 or payload.get("purpose") != "google-publication-approval"
                or payload.get("execution") != execution or payload.get("owner") != owner
                or payload.get("connection") != binding
                or set(responses or {}) != {"approval_choice"}):
            raise ValueError
        response = responses["approval_choice"]
        if not isinstance(response, ElicitResult):
            raise ValueError
        if response.action in {"decline", "cancel"}:
            return payload["version"], None
        if (set(response.content or {}) != {"approval_choice"}
                or response.content["approval_choice"] not in payload["values"]):
            raise ValueError
        if response.content["approval_choice"] == "DENY_ONCE":
            return payload["version"], None
        return payload["version"], ApprovalReply(payload["tool"], payload["digest"], payload["state"], response)
    except Exception:
        raise PermissionError("Invalid or expired publication approval state") from None


def pending_state(document: dict | None, *, now=None) -> str | None:
    if not document:
        return None
    fields = document.get("fields", {})
    state = fields.get("state", {}).get("stringValue")
    try:
        if int(fields["expires_unix"]["integerValue"]) <= (time.time() if now is None else now):
            return "expired"
    except (KeyError, TypeError, ValueError):
        return "expired"
    return state if state in ("ready", "attempting", "uncertain", "inference_started", "done", "revoked") else "uncertain"


def pending_result(state: str, output_format: str | None = None, *, error_code: str | None = None) -> dict:
    status = {"ready": "publication_pending", "attempting": "publication_in_progress",
              "uncertain": "publication_uncertain", "expired": "publication_expired",
              "inference_started": "publication_inference_unconfirmed", "revoked": "publication_revoked"}[state]
    result = {"ok": False, "status": status, "publication_recovery_only": True}
    if output_format:
        result["output_format"] = output_format
    if error_code:
        result["error_code"] = error_code
    return result


class CloudPublicationStore:
    def __init__(self, claims, *, connection_grant, authorization_check, clock=time.time):
        if not valid_grant_key(connection_grant) or not callable(authorization_check):
            raise PermissionError("A verified original connection is required for publication")
        self.claims = claims
        self.binding = denial_key(connection_grant)
        self.authorization_check = authorization_check
        self.clock = clock

    def require_connection(self, document, owner):
        fields = document.get("fields", {})
        if (fields.get("owner", {}).get("stringValue") != owner
                or fields.get(CONNECTION_FIELD, {}).get("stringValue") != self.binding):
            raise PermissionError("Publication belongs to a different or expired connection")
        self.authorization_check()

    def begin(self, execution: str, owner: str, output_format: str) -> None:
        """Create a durable no-duplicate-cost marker before paid inference."""
        if not execution or not owner:
            raise ValueError("Authenticated execution is required")
        self.authorization_check()
        expires = int(self.clock()) + DRAFT_TTL_SECONDS
        fields = {"owner": {"stringValue": owner}, "state": {"stringValue": "inference_started"},
                  CONNECTION_FIELD: {"stringValue": self.binding},
                  "expires_at": {"timestampValue": _timestamp(expires)},
                  "expires_unix": {"integerValue": str(expires)},
                  "output_format": {"stringValue": output_format}}
        response = self.claims.session.request("POST", self.claims.collection_url,
            params={"documentId": self.claims._pending_key(execution)}, json={"fields": fields}, timeout=20)
        response.raise_for_status()
        self.authorization_check()

    def discard_unused(self, execution: str, owner: str) -> None:
        """Drop the marker after a confirmed refusal; no result can exist that a retry would pay for twice."""
        document = self.claims.read_pending(execution)
        if (document and document["fields"].get("owner", {}).get("stringValue") == owner
                and pending_state(document, now=self.clock()) == "inference_started"):
            self.claims.delete(self.claims._pending_key(execution), document)

    def stage(self, execution: str, owner: str, draft: PublicationDraft) -> dict:
        document = self.claims.read_pending(execution)
        if (not document or document["fields"].get("owner", {}).get("stringValue") != owner
                or pending_state(document, now=self.clock()) != "inference_started"):
            raise PermissionError("No matching inference marker for this draft")
        self.require_connection(document, owner)
        raw = json.dumps({"v": 2, "execution": execution, "owner": owner,
                          "connection": self.binding,
                          "draft": draft.payload()}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_DRAFT_BYTES:
            raise ValueError("Completed draft exceeds the bounded checkpoint size")
        expires = int(self.clock()) + DRAFT_TTL_SECONDS
        fields = {"owner": {"stringValue": owner}, "state": {"stringValue": "attempting"},
                  CONNECTION_FIELD: {"stringValue": self.binding},
                  "expires_at": {"timestampValue": _timestamp(expires)},
                  "expires_unix": {"integerValue": str(expires)},
                  "output_format": {"stringValue": draft.output_format},
                  "draft": {"stringValue": _cipher().encrypt(raw).decode("ascii")}}
        staged = self.claims.replace_if_current(self.claims._pending_key(execution), document, fields)
        if staged is None:  # Never overwrite a prior attempt or revoked draft.
            raise PermissionError("Publication state changed before staging")
        try:
            self.authorization_check()
        except ConnectionRevoked:
            self.transition(execution, staged, "revoked")
            raise
        return staged

    def load(self, document: dict, execution: str, owner: str) -> PublicationDraft:
        fields = document["fields"]
        if fields.get("owner", {}).get("stringValue") != owner:
            raise PermissionError("This publication does not belong to the connected account")
        if pending_state(document, now=self.clock()) in (None, "expired", "done", "inference_started", "revoked"):
            raise ValueError("The publication draft is no longer available")
        self.require_connection(document, owner)
        payload = json.loads(_cipher().decrypt(fields["draft"]["stringValue"].encode("ascii"), ttl=DRAFT_TTL_SECONDS))
        if (payload.get("v") != 2 or payload.get("owner") != owner or payload.get("execution") != execution
                or payload.get("connection") != self.binding):
            raise PermissionError("Publication checkpoint binding mismatch")
        return PublicationDraft.from_payload(payload["draft"])

    def transition(self, execution: str, document: dict, state: str, result: dict | None = None) -> dict | None:
        fields = dict(document["fields"])
        fields["state"] = {"stringValue": state}
        if state in ("done", "revoked"):
            fields.pop("draft", None)
        if state == "revoked":
            fields.pop(CONNECTION_FIELD, None)
        if state == "done":
            # Keep only the same small public receipt fields as existing jobs.
            safe = {k: result[k] for k in ("ok", "status", "output_format", "model", "previous_model",
                                          "transcript_file_id", "url") if k in result}
            fields["result"] = {"stringValue": json.dumps(safe, ensure_ascii=False)}
            expires = int(self.clock()) + 7 * 86400
            fields["expires_at"] = {"timestampValue": _timestamp(expires)}
            fields["expires_unix"] = {"integerValue": str(expires)}
        return self.claims.replace_if_current(self.claims._pending_key(execution), document, fields)


def _attempt(store: CloudPublicationStore, execution: str, document: dict, drive, draft: PublicationDraft,
             *, reconcile: bool = False, verify_only: bool = False) -> dict:
    try:
        store.authorization_check()
        result = publish_prepared(drive, draft, reconcile=reconcile, verify_only=verify_only)
    except ConnectionRevoked:
        store.transition(execution, document, "revoked")
        return pending_result("revoked", draft.output_format)
    except DriveApprovalChallenge as challenge:
        # Upstream explicitly paused before execution. Only after the CAS has
        # succeeded is it safe to send the form to a host across requests.
        current = document if verify_only else store.transition(execution, document, "ready")
        if current is None:
            return pending_result("attempting", draft.output_format)
        challenge.document_version = current["updateTime"]
        raise
    except DriveApprovalRequired:
        state = "uncertain" if verify_only else "ready"
        if not verify_only:
            store.transition(execution, document, state)
        return pending_result(state, draft.output_format, error_code="google_approval_required")
    except Exception as exc:
        if not verify_only:
            store.transition(execution, document, "uncertain")
        return pending_result("uncertain", draft.output_format,
                              error_code=exc.code if isinstance(exc, DriveTranscriptionError) else "publication_unconfirmed")
    # The publication succeeded or was verified byte-for-byte. A failure to
    # update the receipt does not justify another write or another paid job.
    try:
        store.transition(execution, document, "done", result)
    except Exception:
        pass
    return result


def publish_with_checkpoint(store: CloudPublicationStore, execution: str, owner: str, drive,
                            draft: PublicationDraft) -> dict:
    try:
        document = store.stage(execution, owner, draft)
    except ConnectionRevoked:
        return pending_result("revoked", draft.output_format)
    except Exception:
        # Inference may already have cost money. Do not publish or invite retry
        # if the durable draft couldn't be recorded.
        return {"ok": False, "status": "publication_uncertain", "output_format": draft.output_format,
                "error_code": "publication_checkpoint_failed", "publication_recovery_only": True}
    try:
        return _attempt(store, execution, document, drive, draft)
    except Exception:
        return pending_result("uncertain", draft.output_format, error_code="publication_checkpoint_failed")


def resume_publication(store: CloudPublicationStore, execution: str, owner: str, drive, *,
                       approval_version: str | None = None) -> dict:
    document = store.claims.read_pending(execution)
    if not document or document.get("fields", {}).get("owner", {}).get("stringValue") != owner:
        raise PermissionError("No pending publication belongs to the connected account")
    fields = document["fields"]
    state = pending_state(document, now=store.clock())
    if state == "done":
        return json.loads(fields["result"]["stringValue"])
    if approval_version is not None and document.get("updateTime") != approval_version:
        raise PermissionError("The approval no longer matches this publication version")
    if state in ("expired", "inference_started", "revoked"):
        return pending_result(state, fields.get("output_format", {}).get("stringValue"))
    draft = store.load(document, execution, owner)
    if state in ("uncertain", "attempting"):
        # Never reissue an ambiguous create or update, even with explicit retry.
        return _attempt(store, execution, document, drive, draft, reconcile=True, verify_only=True)
    claimed = store.transition(execution, document, "attempting")
    if claimed is None:
        return pending_result("attempting", draft.output_format)
    return _attempt(store, execution, claimed, drive, draft, reconcile=True)
