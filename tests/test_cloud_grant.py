"""Worker checkpoint REST contract; no actual credentials or network calls."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from scribeflow.cloud_grant import GrantCheckpoint, ConnectionRevoked, ConnectionCheckFailed, denial_key


KEY = "sf-oauth-v2-" + "a" * 64 + "__" + "b" * 43


def response(fields=None, status=200):
    result = Mock(status_code=status)
    result.json.return_value = {"fields": fields or {}, "updateTime": "2026-01-01T00:00:00Z"}
    if status >= 400:
        result.raise_for_status.side_effect = RuntimeError("private server response")
    return result


def expiry(delta):
    return {"delete_at": {"timestampValue": (datetime.now(timezone.utc) + delta).isoformat()}}


class GrantCheckpointTests(unittest.TestCase):
    def test_live_reads_only_metadata_and_the_exact_grant(self):
        session = Mock()
        session.request.side_effect = [response(expiry(timedelta(hours=1))), response(status=404)]
        checkpoint = GrantCheckpoint("demo-synthetic", session, KEY)
        checkpoint()
        calls = session.request.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].args[1].endswith("/mcp-upstream-tokens/" + KEY))
        self.assertTrue(calls[1].args[1].endswith("/mcp-upstream-tokens/" + denial_key(KEY)))
        for call in calls:
            self.assertEqual(call.args[0], "GET")
            self.assertEqual(call.kwargs["params"], [("mask.fieldPaths", "scribeflow_revoked"), ("mask.fieldPaths", "delete_at")])

    def test_revoked_missing_expired_or_overwritten_grants_fail_closed(self):
        future = expiry(timedelta(hours=1))
        for grant, marker in ((response(future), response({"scribeflow_revoked": {"booleanValue": True}})),
                              (response(status=404), response(status=404)),
                              (response({**future, "scribeflow_revoked": {"booleanValue": True}}), response(status=404)),
                              (response(expiry(timedelta(seconds=-1))), response(status=404))):
            session = Mock()
            session.request.side_effect = [grant, marker]
            with self.assertRaises(ConnectionRevoked):
                GrantCheckpoint("demo-synthetic", session, KEY)()

    def test_database_errors_and_malformed_expiry_are_not_authorization(self):
        for replies in ([response(status=403)], [response(status=503)],
                        [response({}), response(status=404)],
                        [response(expiry(timedelta(hours=1))), response(status=500)]):
            session = Mock()
            session.request.side_effect = replies
            with self.assertRaisesRegex(ConnectionCheckFailed, "Cannot verify"):
                GrantCheckpoint("demo-synthetic", session, KEY)()
        with self.assertRaises(ConnectionCheckFailed):
            GrantCheckpoint("demo-synthetic", Mock(), "../other-collection")
