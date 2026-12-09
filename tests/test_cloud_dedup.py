"""Idempotency and race tests. No real Firestore or paid Cloud Run calls."""

import copy
import hashlib
import os
import threading
import unittest
from functools import partial
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from scribeflow.cloud_dedup import (
    UNKNOWN_SUBMISSION_RETRY_SECONDS,
    DeduplicatingCloudRunJobs,
    FirestoreJobClaims,
    _starting_document,
)


class FakeClaims:
    """Atomic, versioned in-memory equivalent of the Firestore claim adapter."""

    def __init__(self):
        self.lock = threading.Lock()
        self.documents = {}
        self.results = {}
        self.pending = {}
        self.revision = 0

    def _snapshot(self, value):
        return copy.deepcopy(value)

    def _new(self, now, owner, output_format):
        self.revision += 1
        result = _starting_document(now, owner, output_format)
        result["updateTime"] = str(self.revision)
        return result

    def create(self, key, now, *, owner="", output_format="txt"):
        with self.lock:
            if key in self.documents:
                return None
            self.documents[key] = self._new(now, owner, output_format)
            return self._snapshot(self.documents[key])

    def read(self, key):
        with self.lock:
            value = self.documents.get(key)
            return self._snapshot(value) if value else None

    def reset(self, key, previous, now, *, owner="", output_format="txt"):
        with self.lock:
            current = self.documents.get(key)
            if not current or current["updateTime"] != previous["updateTime"]:
                return None
            self.documents[key] = self._new(now, owner, output_format)
            return self._snapshot(self.documents[key])

    def owns_operation(self, owner, operation):
        with self.lock:
            return any(
                record["fields"]["operation"]["stringValue"] == operation
                and record["fields"]["owner"]["stringValue"] == owner
                for record in self.documents.values()
            )

    def publish(self, key, claim, operation):
        with self.lock:
            current = self.documents[key]
            if current["updateTime"] != claim["updateTime"]:
                raise RuntimeError("competing claim")
            current["fields"]["operation"] = {"stringValue": operation}
            self.revision += 1
            current["updateTime"] = str(self.revision)

    def read_result(self, execution):
        return self.results.get(execution)

    def read_pending(self, execution):
        return self.pending.get(execution)


FILE_ID = "file_" + "a" * 26
OPERATION = "projects/p/locations/r/operations/id1234"


class DeduplicationTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock()
        self.backend.start.return_value = {
            "status": "submitted", "operation": OPERATION,
        }
        self.backend.status.return_value = {
            "status": "running", "operation": OPERATION,
        }
        self.claims = FakeClaims()
        self.now = 1_000_000
        self.jobs = DeduplicatingCloudRunJobs(
            self.backend, self.claims, clock=lambda: self.now,
        )
        self.start = partial(self.jobs.start, owner="google-a", drive_envelope="encrypted-a")

    def test_expired_claim_can_be_replaced_before_ttl_deletion(self):
        self.assertEqual(self.start(FILE_ID)["status"], "submitted")
        self.now += 7 * 86400
        self.assertEqual(self.start(FILE_ID)["status"], "submitted")
        self.assertEqual(self.backend.start.call_count, 2)

    def test_reuse_only_respects_same_source_claim_and_never_starts_replacement(self):
        with self.assertRaises(ValueError):
            self.start(FILE_ID, reuse_only=True, replace_existing=True)
        self.backend.start.assert_not_called()
        self.assertEqual(self.start(FILE_ID, reuse_only=True)["status"], "submitted")
        self.assertTrue(self.backend.start.call_args.kwargs["reuse_only"])
        self.assertEqual(self.start(FILE_ID)["status"], "already_running")
        self.backend.start.assert_called_once()

    def test_second_submission_returns_same_running_operation(self):
        self.assertEqual(self.start(FILE_ID)["status"], "submitted")
        repeated = self.start(FILE_ID, keywords=["보험"])
        self.assertEqual(repeated, {
            "status": "already_running", "operation": OPERATION,
            "duplicate": True,
        })
        self.backend.start.assert_called_once_with(
            FILE_ID, keywords=(), prompt="", language="auto", replace_existing=False,
            owner="google-a", drive_envelope="encrypted-a",
        )
        self.assertEqual(len(self.claims.documents), 1)
        self.assertEqual(
            next(iter(self.claims.documents)),
            hashlib.sha256(FILE_ID.encode()).hexdigest(),
        )

    def test_shared_source_deduplicates_without_revealing_the_other_operation(self):
        self.start(FILE_ID, owner="google-a", drive_envelope="encrypted-a")
        duplicate = self.start(FILE_ID, owner="google-b", drive_envelope="encrypted-b")
        self.assertEqual(duplicate, {"status": "already_running", "duplicate": True})
        self.backend.start.assert_called_once()
        self.assertEqual(self.jobs.status(OPERATION, owner="google-a")["status"], "running")
        with self.assertRaises(PermissionError):
            self.jobs.status(OPERATION, owner="google-b")

    def test_completed_source_rechecks_current_drive_and_model(self):
        self.start(FILE_ID)
        self.backend.status.return_value = {
            "status": "completed", "operation": OPERATION,
        }
        self.assertEqual(self.start(FILE_ID)["status"], "submitted")
        self.assertEqual(self.backend.start.call_count, 2)

    def test_actual_result_format_and_owner_survive_retranscription(self):
        self.start(FILE_ID, owner="google-a", drive_envelope="encrypted-a")
        self.backend.status.return_value = {"status": "completed", "operation": OPERATION, "execution": "execution-a"}
        receipt = {"result": "created", "output_format": "txt", "transcript_file_id": "output-id"}
        self.claims.results["execution-a"] = ("google-a", receipt)
        previous = self.jobs.status(OPERATION, owner="google-a")
        self.assertEqual(previous["output_format"], "txt")
        self.assertEqual(previous["transcript_file_id"], "output-id")
        self.backend.start.assert_called_once()
        self.backend.start.return_value = {"status": "submitted", "operation": OPERATION + "-new"}
        self.start(FILE_ID, retry=True, replace_existing=True, owner="google-a", drive_envelope="encrypted-a")
        self.assertEqual(self.jobs.status(OPERATION, owner="google-a")["transcript_file_id"], "output-id")
        with self.assertRaises(PermissionError):
            self.jobs.status(OPERATION, owner="google-b")

    def test_missing_result_does_not_change_completed_execution(self):
        self.start(FILE_ID, owner="google-a", drive_envelope="encrypted-a")
        self.backend.status.return_value = {"status": "completed", "operation": OPERATION, "execution": "execution-a"}
        self.assertEqual(self.jobs.status(OPERATION, owner="google-a"), {
            "status": "completed", "operation": OPERATION, "result_available": False,
        })

    def test_completed_job_rechecks_without_explicit_retry(self):
        self.start(FILE_ID)
        self.backend.status.return_value = {
            "status": "completed", "operation": OPERATION,
        }
        self.assertEqual(
            self.start(FILE_ID)["status"], "submitted",
        )
        self.assertEqual(self.backend.start.call_count, 2)
        self.assertEqual(
            self.start(FILE_ID, retry=True)["status"], "submitted",
        )
        self.assertEqual(self.backend.start.call_count, 3)

    def test_explicit_retry_after_failure_replaces_claim(self):
        self.start(FILE_ID)
        self.backend.status.return_value = {
            "status": "failed", "operation": OPERATION,
        }
        self.assertEqual(self.start(FILE_ID)["status"], "previous_failed")
        self.backend.start.assert_called_once()
        self.assertEqual(
            self.start(FILE_ID, retry=True)["status"], "submitted",
        )
        self.assertEqual(self.backend.start.call_count, 2)

    def test_paid_publication_pending_blocks_even_explicit_inference_retry(self):
        self.start(FILE_ID)
        self.backend.status.return_value = {"status": "completed", "operation": OPERATION, "execution": "execution-a"}
        self.claims.results["execution-a"] = ("google-a", {"result": "publication_pending", "output_format": "txt"})
        self.claims.pending["execution-a"] = {"fields": {"owner": {"stringValue": "google-a"},
            "state": {"stringValue": "ready"}, "expires_unix": {"integerValue": "4102444800"},
            "draft": {"stringValue": "encrypted-private-data"}}}
        repeated = self.start(FILE_ID, retry=True)
        self.assertEqual(repeated["status"], "publication_pending")
        self.assertTrue(repeated["publication_recovery_only"])
        self.assertNotIn("encrypted-private-data", str(repeated))
        self.backend.start.assert_called_once()
        status = self.jobs.status(OPERATION, owner="google-a")
        self.assertEqual(status["result"], "publication_pending")
        self.assertNotIn("encrypted-private-data", str(status))
        self.claims.pending["execution-a"] = {"fields": {"owner": {"stringValue": "google-a"},
            "state": {"stringValue": "done"}, "expires_unix": {"integerValue": "4102444800"}, "result": {"stringValue": '{"status":"created","transcript_file_id":"output-id"}'}}}
        self.assertEqual(self.jobs.status(OPERATION, owner="google-a")["result"], "created")

    def test_revoked_publication_keeps_no_duplicate_cost_guard(self):
        self.start(FILE_ID)
        self.backend.status.return_value = {"status": "completed", "operation": OPERATION, "execution": "execution-a"}
        self.claims.pending["execution-a"] = {"fields": {"owner": {"stringValue": "google-a"},
            "state": {"stringValue": "revoked"}, "expires_unix": {"integerValue": "4102444800"}}}
        for mode in ({}, {"retry": True}, {"reuse_only": True}):
            result = self.start(FILE_ID, **mode)
            self.assertEqual(result["status"], "publication_revoked")
            self.assertTrue(result["publication_recovery_only"])
        self.assertEqual(self.jobs.status(OPERATION, owner="google-a")["result"], "publication_revoked")
        self.backend.start.assert_called_once()

    def test_marker_without_receipt_blocks_paid_retry_and_hides_other_owner(self):
        self.start(FILE_ID)
        self.backend.status.return_value = {"status": "failed", "operation": OPERATION, "execution": "execution-a"}
        self.claims.pending["execution-a"] = {"fields": {"owner": {"stringValue": "google-a"},
            "state": {"stringValue": "inference_started"}, "expires_unix": {"integerValue": "4102444800"}}}
        self.assertEqual(self.start(FILE_ID, retry=True)["status"], "publication_inference_unconfirmed")
        other = self.start(FILE_ID, retry=True, owner="google-b", drive_envelope="encrypted-b")
        self.assertNotIn("operation", other)
        self.backend.start.assert_called_once()

    def test_inference_failure_keeps_safe_error_code_without_allowing_retry(self):
        self.start(FILE_ID)
        self.backend.status.return_value = {"status": "failed", "operation": OPERATION, "execution": "execution-a"}
        self.claims.results["execution-a"] = ("google-a", {"result": "failed", "error_code": "gemini_max_tokens"})
        self.claims.pending["execution-a"] = {"fields": {"owner": {"stringValue": "google-a"},
            "state": {"stringValue": "inference_started"}, "expires_unix": {"integerValue": "4102444800"}}}
        status = self.jobs.status(OPERATION, owner="google-a")
        self.assertEqual(status["status"], "publication_inference_unconfirmed")
        self.assertEqual(status["error_code"], "gemini_max_tokens")
        self.assertTrue(status["publication_recovery_only"])
        self.assertEqual(self.start(FILE_ID, retry=True)["status"], "publication_inference_unconfirmed")
        self.backend.start.assert_called_once()
        with self.assertRaises(PermissionError):
            self.jobs.status(OPERATION, owner="google-b")

    def test_uncertain_network_response_does_not_auto_resubmit(self):
        self.backend.start.side_effect = TimeoutError("unknown Cloud Run result")
        with self.assertRaises(TimeoutError):
            self.start(FILE_ID)
        self.backend.start.reset_mock(side_effect=True)
        self.assertEqual(self.start(FILE_ID)["status"], "already_submitting")
        self.now += UNKNOWN_SUBMISSION_RETRY_SECONDS + 1
        self.assertEqual(
            self.start(FILE_ID)["status"], "submission_unconfirmed",
        )
        self.backend.start.assert_not_called()
        self.backend.start.return_value = {
            "status": "submitted", "operation": OPERATION,
        }
        self.assertEqual(
            self.start(FILE_ID, retry=True)["status"], "submitted",
        )
        self.backend.start.assert_called_once()

    def test_status_outage_never_launches_a_duplicate(self):
        self.start(FILE_ID)
        self.backend.status.side_effect = RuntimeError("cloud API offline")
        repeated = self.start(FILE_ID)
        self.assertEqual(repeated["status"], "operation_unavailable")
        self.assertTrue(repeated["retry_requires_confirmation"])
        self.backend.start.assert_called_once()

    def test_expired_operation_must_be_explicitly_retried(self):
        self.start(FILE_ID)
        self.backend.status.side_effect = RuntimeError("operation no longer available")
        self.now += UNKNOWN_SUBMISSION_RETRY_SECONDS + 10
        old = self.start(FILE_ID)
        self.assertEqual(old["status"], "operation_unavailable")
        self.backend.start.assert_called_once()
        self.backend.status.reset_mock(side_effect=True)
        self.backend.status.side_effect = RuntimeError("expired")
        self.assertEqual(
            self.start(FILE_ID, retry=True)["status"], "submitted",
        )
        self.assertEqual(self.backend.start.call_count, 2)

    def test_claim_expiration_is_seven_days_and_extended_on_retry(self):
        from datetime import datetime, timezone

        first = self.start(FILE_ID)
        self.assertEqual(first["status"], "submitted")
        key = next(iter(self.claims.documents))
        record = self.claims.read(key)
        expiry = datetime.fromisoformat(
            record["fields"]["expires_at"]["timestampValue"].replace("Z", "+00:00")
        )
        self.assertEqual(
            (expiry - datetime.fromtimestamp(self.now, tz=timezone.utc)).days, 7,
        )
        self.backend.status.return_value = {
            "status": "failed", "operation": OPERATION,
        }
        self.now += 100
        self.start(FILE_ID, retry=True)
        updated = self.claims.read(key)
        self.assertNotEqual(
            record["fields"]["expires_at"],
            updated["fields"]["expires_at"],
        )

    def test_claim_store_outage_fails_closed_before_billable_request(self):
        self.claims.create = Mock(side_effect=RuntimeError("Firestore unavailable"))
        with self.assertRaises(RuntimeError):
            self.start(FILE_ID)
        self.backend.start.assert_not_called()

    def test_reject_invalid_options_before_reserving(self):
        for kwargs in (
            {"file_id": "../wrong-id"},
            {"file_id": FILE_ID, "keywords": [""]},
            {"file_id": FILE_ID, "retry": "yes"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.start(**kwargs)
        self.assertEqual(self.claims.documents, {})
        self.backend.start.assert_not_called()

    def test_failed_claim_publication_keeps_job_operation_visible(self):
        self.claims.publish = Mock(side_effect=RuntimeError("Firestore offline"))
        result = self.start(FILE_ID)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["operation"], OPERATION)
        self.assertIn("warning", result)
        self.assertEqual(self.start(FILE_ID)["status"], "already_submitting")
        self.backend.start.assert_called_once()

    def test_concurrent_requests_cannot_start_twice(self):
        started = threading.Event()
        continue_job = threading.Event()

        def delayed_start(*args, **kwargs):
            started.set()
            self.assertTrue(continue_job.wait(timeout=5))
            return {"status": "submitted", "operation": OPERATION}

        self.backend.start.side_effect = delayed_start
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.start, FILE_ID)
            self.assertTrue(started.wait(timeout=5))
            second = pool.submit(self.start, FILE_ID)
            self.assertEqual(second.result(timeout=5)["status"], "already_submitting")
            continue_job.set()
            self.assertEqual(first.result(timeout=5)["status"], "submitted")
        self.backend.start.assert_called_once()


class FirestoreRestClaimsTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.claims = FirestoreJobClaims("sample-cloud-project", self.session)
        self.key = hashlib.sha256(FILE_ID.encode()).hexdigest()

    def response(self, status, document=None):
        reply = Mock()
        reply.status_code = status
        reply.json.return_value = document or {}
        if status >= 400:
            reply.raise_for_status.side_effect = RuntimeError(str(status))
        return reply

    def test_atomic_create_only_writes_hash_not_raw_file_id(self):
        created = {"updateTime": "2026-11-14T00:00:00Z", **_starting_document(10)}
        self.session.request.return_value = self.response(200, created)
        self.assertEqual(self.claims.create(self.key, 10), created)
        args, kwargs = self.session.request.call_args
        self.assertEqual(args[0], "POST")
        self.assertEqual(kwargs["params"]["documentId"], self.key)
        self.assertNotIn(FILE_ID, repr(kwargs))
        self.assertEqual(kwargs["timeout"], 20)

    def test_conflict_does_not_overwrite_existing_claim(self):
        self.session.request.return_value = self.response(409)
        self.assertIsNone(self.claims.create(self.key, 11))

    def test_conditional_retry_uses_previous_update_time(self):
        old = {"updateTime": "2026-11-14T00:00:00Z", **_starting_document(10)}
        self.session.request.return_value = self.response(400, {"error": {"status": "FAILED_PRECONDITION"}})
        self.assertIsNone(self.claims.reset(self.key, old, 11))
        args, kwargs = self.session.request.call_args
        self.assertEqual(args[0], "POST")
        self.assertTrue(args[1].endswith("/documents:commit"))
        self.assertEqual(
            kwargs["json"]["writes"][0]["currentDocument"]["updateTime"], old["updateTime"],
        )

    def test_commit_invalid_argument_is_not_treated_as_a_lost_race(self):
        self.session.request.return_value = self.response(400, {"error": {"status": "INVALID_ARGUMENT"}})
        with self.assertRaises(RuntimeError):
            self.claims.reset(self.key, {"updateTime": "2026-11-14T00:00:00Z"}, 11)

    def test_commit_requires_a_server_version_and_returns_the_exact_fields(self):
        old = {"updateTime": "2026-11-14T00:00:00Z"}
        new = "2026-11-14T00:00:01.123456Z"
        self.session.request.return_value = self.response(200, {"writeResults": [{"updateTime": new}]})
        self.assertEqual(self.claims.reset(self.key, old, 11), {**_starting_document(11), "updateTime": new})
        self.session.request.return_value = self.response(200, {"writeResults": [{}]})
        with self.assertRaises(ValueError):
            self.claims.reset(self.key, old, 11)

    def test_delete_releases_only_the_claimed_version(self):
        claim = {"updateTime": "2026-11-14T00:00:00Z"}
        for status, released in ((200, True), (404, False), (409, False), (412, False)):
            with self.subTest(status=status):
                self.session.request.return_value = self.response(status, {"writeResults": [{}]} if status == 200 else None)
                self.assertEqual(self.claims.delete(self.key, claim), released)
                args, kwargs = self.session.request.call_args
                self.assertEqual(args[0], "POST")
                self.assertTrue(args[1].endswith("/documents:commit"))
                write, = kwargs["json"]["writes"]
                self.assertTrue(write["delete"].endswith("/" + self.key))
                self.assertEqual(write["currentDocument"]["updateTime"], claim["updateTime"])

    def test_publish_is_conditional_on_owner_version(self):
        old = {"updateTime": "2026-11-14T00:00:00Z", **_starting_document(10)}
        self.session.request.return_value = self.response(200, {"writeResults": [{"updateTime": "2026-11-14T00:00:01Z"}]})
        self.claims.publish(self.key, old, OPERATION)
        _, kwargs = self.session.request.call_args
        write, = kwargs["json"]["writes"]
        self.assertEqual(
            write["currentDocument"]["updateTime"], old["updateTime"],
        )
        fields = write["update"]["fields"]
        self.assertEqual(
            fields["operation"]["stringValue"], OPERATION,
        )
        self.assertIn("timestampValue", fields["expires_at"])
        self.session.request.return_value = self.response(400, {"error": {"status": "FAILED_PRECONDITION"}})
        with self.assertRaises(RuntimeError):
            self.claims.publish(self.key, old, OPERATION)

    def test_result_receipt_uses_existing_collection_and_expiration(self):
        self.session.request.return_value = self.response(200)
        receipt = {"result": "created", "transcript_file_id": "output-id", "output_format": "md"}
        self.claims.write_result("execution-a", "owner-a", receipt)
        args, kwargs = self.session.request.call_args
        self.assertTrue(args[1].endswith("/result_" + hashlib.sha256(b"execution-a").hexdigest()))
        fields = kwargs["json"]["fields"]
        self.assertIn("expires_at", fields)
        self.session.request.return_value = self.response(200, {"fields": fields})
        self.assertEqual(self.claims.read_result("execution-a"), ("owner-a", receipt))

    def test_expired_or_invalid_receipt_never_returned_before_native_ttl(self):
        fields = {"owner": {"stringValue": "owner-a"}, "result": {"stringValue": '{"transcript_file_id":"private-id"}'}}
        for expiry in ({}, {"timestampValue": "invalid"}, {"timestampValue": "2000-01-01T00:00:00Z"}):
            fields["expires_at"] = expiry
            self.session.request.return_value = self.response(200, {"fields": fields})
            self.assertIsNone(self.claims.read_result("execution-a"))
            self.session.request.return_value = self.response(200, [{"document": {"fields": fields}}])
            self.assertFalse(self.claims.owns_operation("owner-a", OPERATION))
        fields["expires_at"] = {"timestampValue": "2099-01-01T00:00:00Z"}
        self.session.request.return_value = self.response(200, [{"document": {"fields": fields}}])
        self.assertTrue(self.claims.owns_operation("owner-a", OPERATION))

if __name__ == "__main__":
    unittest.main()
