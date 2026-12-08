"""Worker authorization checkpoints without reading stored OAuth tokens."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

UPSTREAM_COLLECTION = "mcp-upstream-tokens"
REVOKED_FIELD = "scribeflow_revoked"
CONNECTION_CLAIM = "scribeflow_connection_grant"
_KEY = re.compile(r"sf-oauth-v2-[0-9a-f]{64}__[A-Za-z0-9_-]{43}")


class ConnectionRevoked(PermissionError):
    code = "connection_revoked"


class ConnectionCheckFailed(PermissionError):
    code = "connection_check_failed"


def valid_grant_key(key):
    return isinstance(key, str) and _KEY.fullmatch(key) is not None


def denial_key(key):
    return "sf-revoked-v1-" + hashlib.sha256(key.encode("utf-8")).hexdigest()


class GrantCheckpoint:
    """Read only expiry/denial metadata; fail closed if state cannot be verified."""

    def __init__(self, project, session, key):
        from .cloud_dedup import DATABASE
        from key_value.aio.stores.firestore import FirestoreV1CollectionSanitizationStrategy, FirestoreV1KeySanitizationStrategy
        if not valid_grant_key(key):
            raise ConnectionCheckFailed("Invalid connection binding")
        collection = FirestoreV1CollectionSanitizationStrategy().sanitize(UPSTREAM_COLLECTION)
        sanitizer = FirestoreV1KeySanitizationStrategy()
        self.url = f"https://firestore.googleapis.com/v1/projects/{project}/databases/{DATABASE}/documents/{collection}/"
        self.key = sanitizer.sanitize(key)
        self.denial = sanitizer.sanitize(denial_key(key))
        self.session = session

    def _read(self, key):
        response = self.session.request("GET", self.url + key, timeout=15,
            params=[("mask.fieldPaths", REVOKED_FIELD), ("mask.fieldPaths", "delete_at")])
        if response.status_code == 404:
            return None
        response.raise_for_status()
        document = response.json()
        if not isinstance(document.get("fields"), dict) or not document.get("updateTime"):
            raise ValueError("Missing grant state")
        return document["fields"]

    def __call__(self):
        try:
            # Read the independent marker last, including when a stale writer
            # recreated the original grant. Never decrypt stored credentials.
            fields = self._read(self.key)
            marker = self._read(self.denial)
            if fields is None or marker is not None or fields.get(REVOKED_FIELD, {}).get("booleanValue") is True:
                raise ConnectionRevoked("The job's original connection has ended")
            expiry = datetime.fromisoformat(fields["delete_at"]["timestampValue"].replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                raise ValueError("Missing expiry timezone")
            if expiry <= datetime.now(timezone.utc):
                raise ConnectionRevoked("The job's original connection has expired")
        except ConnectionRevoked:
            raise
        except Exception:
            raise ConnectionCheckFailed("Cannot verify the job's original connection") from None
