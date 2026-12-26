"""Encrypted, bounded continuation tests with no Google or model API calls."""

import copy
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
from scribeflow.cloud_dedup import FirestoreJobClaims
from scribeflow.cloud_publication import (CloudPublicationStore, DRAFT_TTL_SECONDS, CONNECTION_FIELD,
    pending_state, publish_with_checkpoint, resume_publication)
from scribeflow.drive_mcp import DriveApprovalRequired
from scribeflow.cloud_grant import ConnectionRevoked
from scribeflow.drive_transcription import PublicationDraft
from scribeflow.provenance import stamp_transcript


class MemoryClaims(FirestoreJobClaims):
    """Firestore CAS behavior for the actual store adapter."""
    def __init__(self):
        self.docs = {}
        self.version = 0
        super().__init__("synthetic-project", SimpleNamespace(request=Mock(side_effect=self.request)))

    def read_pending(self, execution):
        return copy.deepcopy(self.docs.get(self._pending_key(execution)))

    def request(self, method, url, *, params=None, json, timeout):
        if method == "POST" and url == self.documents_url + ":commit":
            write, = json["writes"]
            if "delete" in write:
                del self.docs[write["delete"].rsplit("/", 1)[1]]
                return self.response(200, {"writeResults": [{}]})
            key = write["update"]["name"].rsplit("/", 1)[1]
            if key not in self.docs or self.docs[key]["updateTime"] != write["currentDocument"]["updateTime"]:
                return self.response(400, {"error": {"status": "FAILED_PRECONDITION"}})
            self.version += 1
            self.docs[key] = {"updateTime": str(self.version), "fields": copy.deepcopy(write["update"]["fields"])}
            return self.response(200, {"writeResults": [{"updateTime": str(self.version)}]})
        elif method == "POST" and url == self.collection_url:
            key = params["documentId"]
            if key in self.docs:
                return self.response(409)
        else:
            raise AssertionError(method)
        self.version += 1
        self.docs[key] = {"updateTime": str(self.version), **copy.deepcopy(json)}
        return self.response(200, self.docs[key])

    @staticmethod
    def response(code, body=None):
        result = Mock(status_code=code)
        result.json.return_value = copy.deepcopy(body)
        if code != 200:
            result.raise_for_status.side_effect = RuntimeError("Firestore error")
        return result


class PublicationCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.claims = MemoryClaims()
        self.grant = "sf-oauth-v2-" + "a" * 64 + "__" + "b" * 43
        self.guard = Mock()
        self.store = CloudPublicationStore(self.claims, connection_grant=self.grant, authorization_check=self.guard, clock=lambda: self.now)
        self.execution, self.owner = "execution-a", "owner-a"
        self.source_sha = "a" * 64
        self.data = stamp_transcript("Private completed speech", self.source_sha).encode()
        self.draft = PublicationDraft(
            source={"id": "audio-id", "title": "recording.m4a", "parentId": "folder-id", "etag": "v1",
                    "unneeded": "private extra metadata"}, source_sha=self.source_sha,
            desired="recording.txt", selected=None, old_sha=None, data=self.data,
            output_format="txt", model="gpt-transcribe", previous_model=None, replace_existing=False,
        )
        key = patch.dict(os.environ, {"SCRIBEFLOW_DRIVE_JOB_KEY": Fernet.generate_key().decode()})
        key.start()
        self.addCleanup(key.stop)
        self.store.begin(self.execution, self.owner, "txt")
        self.result = {"ok": True, "status": "created", "output_format": "txt", "transcript_file_id": "output-id",
                       "url": "https://drive.google.com/file/d/output-id/view", "transcript_name": "private filename"}

    def test_checkpoint_encrypted_owner_bound_expiring_and_cas(self):
        doc = self.store.stage(self.execution, self.owner, self.draft)
        self.assertNotIn("Private completed speech", str(doc))
        self.assertNotIn("private extra metadata", str(doc))
        self.assertEqual(self.store.load(doc, self.execution, self.owner).data, self.data)
        self.assertNotIn("unneeded", self.store.load(doc, self.execution, self.owner).source)
        with self.assertRaises(PermissionError):
            self.store.load(doc, self.execution, "other-owner")
        with self.assertRaises(PermissionError):
            self.store.load(doc, "other-execution", self.owner)
        self.assertIsNotNone(self.store.transition(self.execution, doc, "ready"))
        self.assertIsNone(self.store.transition(self.execution, doc, "attempting"))
        self.now += DRAFT_TTL_SECONDS + 1
        self.assertEqual(pending_state(doc, now=self.now), "expired")
        with self.assertRaises(ValueError):
            self.store.load(doc, self.execution, self.owner)

    def test_approval_decline_retains_draft_then_resume_only_publishes(self):
        with patch("scribeflow.cloud_publication.publish_prepared", side_effect=[DriveApprovalRequired("approval"), self.result]) as publish:
            result = publish_with_checkpoint(self.store, self.execution, self.owner, object(), self.draft)
            self.assertEqual(result["status"], "publication_pending")
            doc = self.claims.read_pending(self.execution)
            self.assertEqual(pending_state(doc), "ready")
            with self.assertRaises(PermissionError):
                resume_publication(self.store, self.execution, "wrong-owner", object())
            self.assertTrue(resume_publication(self.store, self.execution, self.owner, object())["ok"])
            self.assertEqual(publish.call_count, 2)
            self.assertTrue(publish.call_args.kwargs["reconcile"])
            self.assertFalse(publish.call_args.kwargs["verify_only"])
            done = self.claims.read_pending(self.execution)["fields"]
            self.assertNotIn("draft", done)
            self.assertNotIn("private filename", str(done))
            self.assertEqual(resume_publication(self.store, self.execution, self.owner, object())["transcript_file_id"], "output-id")
            self.assertEqual(publish.call_count, 2)

    def test_unknown_write_is_reconciled_without_another_write(self):
        with patch("scribeflow.cloud_publication.publish_prepared", side_effect=[TimeoutError("lost response"), self.result]) as publish:
            result = publish_with_checkpoint(self.store, self.execution, self.owner, object(), self.draft)
            self.assertEqual(result["status"], "publication_uncertain")
            self.assertTrue(resume_publication(self.store, self.execution, self.owner, object())["ok"])
            self.assertTrue(publish.call_args.kwargs["verify_only"])

    def test_completed_receipt_expires_even_if_firestore_has_not_deleted_it(self):
        with patch("scribeflow.cloud_publication.publish_prepared", return_value=self.result) as publish:
            self.assertTrue(publish_with_checkpoint(self.store, self.execution, self.owner, object(), self.draft)["ok"])
            self.now += 7 * 86400 + 1
            result = resume_publication(self.store, self.execution, self.owner, object())
            self.assertEqual(result["status"], "publication_expired")
            self.assertNotIn("transcript_file_id", result)
            publish.assert_called_once()

    def test_refused_inference_releases_only_its_own_unused_marker(self):
        self.store.discard_unused(self.execution, "owner-b")
        self.assertIsNotNone(self.claims.read_pending(self.execution))
        self.store.discard_unused(self.execution, self.owner)
        self.assertIsNone(self.claims.read_pending(self.execution))
        self.store.begin(self.execution, self.owner, "txt")
        self.store.stage(self.execution, self.owner, self.draft)
        self.store.discard_unused(self.execution, self.owner)
        self.assertIsNotNone(self.claims.read_pending(self.execution))

    def test_inference_marker_without_text_never_restarts_inference_or_writes(self):
        with patch("scribeflow.cloud_publication.publish_prepared") as publish:
            result = resume_publication(self.store, self.execution, self.owner, object())
            self.assertEqual(result["status"], "publication_inference_unconfirmed")
            publish.assert_not_called()

    def test_stage_failure_does_not_publish(self):
        with patch.object(self.store, "stage", side_effect=RuntimeError("unavailable")), patch("scribeflow.cloud_publication.publish_prepared") as publish:
            result = publish_with_checkpoint(self.store, self.execution, self.owner, object(), self.draft)
            self.assertEqual(result["error_code"], "publication_checkpoint_failed")
            publish.assert_not_called()

    def test_other_connection_cannot_recover_draft_even_with_same_google_subject(self):
        document = self.store.stage(self.execution, self.owner, self.draft)
        self.store.transition(self.execution, document, "ready")
        other = CloudPublicationStore(self.claims,
            connection_grant="sf-oauth-v2-" + "a" * 64 + "__" + "c" * 43,
            authorization_check=Mock(), clock=lambda: self.now)
        with patch("scribeflow.cloud_publication.publish_prepared") as publish:
            with self.assertRaises(PermissionError):
                resume_publication(other, self.execution, self.owner, object())
            # Old unbound drafts are not assigned to another connection.
            self.claims.docs[self.claims._pending_key(self.execution)]["fields"].pop(CONNECTION_FIELD)
            with self.assertRaises(PermissionError):
                resume_publication(self.store, self.execution, self.owner, object())
            publish.assert_not_called()

    def test_revocation_after_stage_removes_ciphertext_and_keeps_no_retry_marker(self):
        self.guard.side_effect = [None, ConnectionRevoked("synthetic revoke")]
        with patch("scribeflow.cloud_publication.publish_prepared") as publish:
            result = publish_with_checkpoint(self.store, self.execution, self.owner, object(), self.draft)
            self.assertEqual(result["status"], "publication_revoked")
            self.assertTrue(result["publication_recovery_only"])
            fields = self.claims.read_pending(self.execution)["fields"]
            self.assertEqual(fields["state"]["stringValue"], "revoked")
            self.assertNotIn("draft", fields)
            self.assertNotIn(CONNECTION_FIELD, fields)
            self.assertEqual(resume_publication(self.store, self.execution, self.owner, object())["status"], "publication_revoked")
            publish.assert_not_called()

    def test_revocation_during_publication_removes_draft_and_blocks_resume(self):
        with patch("scribeflow.cloud_publication.publish_prepared", side_effect=ConnectionRevoked("synthetic revoke")) as publish:
            result = publish_with_checkpoint(self.store, self.execution, self.owner, object(), self.draft)
            self.assertEqual(result["status"], "publication_revoked")
            self.assertNotIn("draft", self.claims.read_pending(self.execution)["fields"])
            self.assertEqual(resume_publication(self.store, self.execution, self.owner, object())["status"], "publication_revoked")
            publish.assert_called_once()

    def test_real_google_form_encrypted_bound_to_owner_and_document_version(self):
        from mcp.types import ElicitResult, InputRequiredResult
        from scribeflow.cloud_publication import approval_prompt, approval_reply
        from scribeflow.drive_mcp import DriveApprovalChallenge

        upstream = InputRequiredResult.model_validate({"resultType": "input_required", "requestState": "google-original-state",
            "inputRequests": {"approval_choice": {"method": "elicitation/create", "params": {"mode": "form",
            "message": "Approve exact write", "requestedSchema": {"type": "object", "properties": {"approval_choice": {
            "type": "string", "enum": ["ALLOW_ONCE", "DENY_ONCE"], "enumNames": ["Allow once", "Don't allow"]}}}}}}})
        doc = self.store.stage(self.execution, self.owner, self.draft)
        self.store.transition(self.execution, doc, "ready")
        challenge = DriveApprovalChallenge("create_file", {"textContent": "private text"}, upstream)
        with patch("scribeflow.cloud_publication.publish_prepared", side_effect=challenge):
            with self.assertRaises(DriveApprovalChallenge) as caught:
                resume_publication(self.store, self.execution, self.owner, object())
        prompt = approval_prompt(caught.exception, self.execution, self.owner, self.store.binding)
        self.assertEqual(prompt.input_requests, upstream.input_requests)
        self.assertNotIn("google-original-state", prompt.request_state)
        self.assertNotIn("private text", prompt.request_state)
        self.assertEqual(challenge.document_version, self.claims.read_pending(self.execution)["updateTime"])
        responses = {"approval_choice": ElicitResult(action="accept", content={"approval_choice": "ALLOW_ONCE"})}
        version, reply = approval_reply(prompt.request_state, responses, self.execution, self.owner, self.store.binding)
        self.assertEqual(reply.request_state, "google-original-state")
        self.assertEqual(reply.argument_digest, challenge.argument_digest)
        for other_execution, other_owner in (("other", self.owner), (self.execution, "other")):
            with self.assertRaises(PermissionError):
                approval_reply(prompt.request_state, responses, other_execution, other_owner, self.store.binding)
        with self.assertRaises(PermissionError):
            approval_reply(prompt.request_state, responses, self.execution, self.owner, "different-connection")
        with self.assertRaises(PermissionError):
            approval_reply(prompt.request_state + "x", responses, self.execution, self.owner, self.store.binding)
        with self.assertRaises(PermissionError):
            approval_reply(prompt.request_state, {"approval_choice": ElicitResult(action="accept", content={"approval_choice": "INVENTED"})}, self.execution, self.owner, self.store.binding)
        self.assertIsNone(approval_reply(prompt.request_state, {"approval_choice": ElicitResult(action="decline")}, self.execution, self.owner, self.store.binding)[1])
        with patch("scribeflow.cloud_publication.publish_prepared", return_value=self.result) as publish:
            with self.assertRaises(PermissionError):
                resume_publication(self.store, self.execution, self.owner, object(), approval_version="stale")
            publish.assert_not_called()
            self.assertTrue(resume_publication(self.store, self.execution, self.owner, object(), approval_version=version)["ok"])
            self.assertTrue(resume_publication(self.store, self.execution, self.owner, object(), approval_version=version)["ok"])
            publish.assert_called_once()

    def test_gateway_modern_approval_survives_new_server_instance(self):
        import asyncio
        from fastmcp import Client
        from fastmcp.client.elicitation import ElicitResult as ClientElicitResult
        from fastmcp.server.auth import AccessToken
        from key_value.aio.stores.memory import MemoryStore
        from mcp.shared.exceptions import MCPError
        from mcp.types import ElicitResult, InputRequiredResult, CallToolResult
        from scribeflow.cloud_gateway import create_server
        from scribeflow.drive_mcp import DriveApprovalChallenge, PROTOCOL_VERSION
        from scribeflow.linked_drive import DRIVE_SCOPE

        upstream = InputRequiredResult.model_validate({"resultType": "input_required", "requestState": "google-original-state",
            "inputRequests": {"approval_choice": {"method": "elicitation/create", "params": {"mode": "form",
            "message": "Synthetic exact write", "requestedSchema": {"type": "object", "properties": {"approval_choice": {
            "type": "string", "enum": ["ALLOW_ONCE", "DENY_ONCE"], "enumNames": ["Allow once", "Don't allow"]}}}}}}})
        operation = "projects/sample/locations/test/operations/op"
        doc = self.store.stage(self.execution, self.owner, self.draft)
        self.store.transition(self.execution, doc, "ready")
        grant = AccessToken(token="synthetic-token", client_id="test", scopes=[DRIVE_SCOPE],
                            expires_at=self.now + 3600, claims={"sub": self.owner, "email": "owner@example.com", "email_verified": True, "scribeflow_connection_grant": self.grant})
        settings = {"SCRIBEFLOW_MCP_URL": "https://synthetic.example.com", "SCRIBEFLOW_GOOGLE_EMAIL": "owner@example.com",
                    "SCRIBEFLOW_GOOGLE_CLIENT_ID": "test.apps.googleusercontent.com", "SCRIBEFLOW_GOOGLE_CLIENT_SECRET": "synthetic",
                    "SCRIBEFLOW_OAUTH_SEED": "s" * 64, "GOOGLE_CLOUD_PROJECT": "sample"}
        calls = []

        def publish(drive, draft, **kwargs):
            calls.append(drive.approval_reply)
            if drive.approval_reply is None:
                raise DriveApprovalChallenge("create_file", {"textContent": draft.data.decode()}, upstream)
            self.assertEqual(drive.approval_reply.request_state, "google-original-state")
            self.assertEqual(drive.approval_reply.response.content, {"approval_choice": "ALLOW_ONCE"})
            return self.result

        trashed = []

        def trash(drive, file_ids):
            if drive.approval_reply is None:
                challenge = DriveApprovalChallenge("trash_file", {"fileId": file_ids[0]}, upstream)
                challenge.document_version = "etag-1"
                raise challenge
            trashed.extend(file_ids)
            return {"ok": True, "files": [{"status": "trashed"}]}

        async def no_auto_answer(*args):
            self.fail("The caller must supply the explicit wire response")
            return ClientElicitResult(action="decline")

        async def check():
            async with Client(create_server(), mode=PROTOCOL_VERSION, elicitation_handler=no_auto_answer) as client:
                first = await client.session.call_tool("publish_transcription", {"operation": operation}, allow_input_required=True)
                self.assertIsInstance(first, InputRequiredResult)
                self.assertEqual(first.input_requests, upstream.input_requests)
                self.assertNotIn("google-original-state", first.request_state)
            # A new gateway instance models a restart/scale-to-zero cold start.
            async with Client(create_server(), mode=PROTOCOL_VERSION, elicitation_handler=no_auto_answer) as client:
                second = await client.session.call_tool("publish_transcription", {"operation": operation}, allow_input_required=True,
                    request_state=first.request_state, input_responses={"approval_choice": ElicitResult(action="accept", content={"approval_choice": "ALLOW_ONCE"})})
                self.assertIsInstance(second, CallToolResult)
                self.assertFalse(second.is_error)
                self.assertEqual(second.structured_content["transcript_file_id"], "output-id")
                # The same relay asks before trashing and binds the answer to that file.
                file_id = "transcript_" + "t" * 20
                asked = await client.session.call_tool("trash_transcriptions", {"transcript_file_ids": [file_id]}, allow_input_required=True)
                self.assertIsInstance(asked, InputRequiredResult)
                answer = {"approval_choice": ElicitResult(action="accept", content={"approval_choice": "ALLOW_ONCE"})}
                with self.assertRaises(MCPError):
                    await client.session.call_tool("trash_transcriptions", {"transcript_file_ids": ["x" * 20]}, allow_input_required=True,
                        request_state=asked.request_state, input_responses=answer)
                self.assertEqual(trashed, [])
                declined = await client.session.call_tool("trash_transcriptions", {"transcript_file_ids": [file_id]}, allow_input_required=True,
                    request_state=asked.request_state, input_responses={"approval_choice": ElicitResult(action="decline")})
                self.assertEqual(declined.structured_content["status"], "approval_declined")
                done = await client.session.call_tool("trash_transcriptions", {"transcript_file_ids": [file_id]}, allow_input_required=True,
                    request_state=asked.request_state, input_responses=answer)
                self.assertEqual(done.structured_content["files"][0]["status"], "trashed")

        with patch.dict(os.environ, settings), patch("scribeflow.cloud_gateway.CloudRunJobs") as jobs, \
             patch("scribeflow.cloud_gateway._oauth_store", side_effect=lambda *args: MemoryStore()), \
             patch("scribeflow.cloud_gateway.FirestoreJobClaims", return_value=self.claims), \
             patch("scribeflow.cloud_gateway.GrantCheckpoint", return_value=self.guard), \
             patch("fastmcp.server.dependencies.get_access_token", return_value=grant), \
             patch("scribeflow.cloud_gateway.trash_transcripts", side_effect=trash), \
             patch("scribeflow.cloud_publication.publish_prepared", side_effect=publish):
            jobs.return_value.status.return_value = {"status": "completed", "execution": self.execution}
            asyncio.run(check())
        self.assertEqual(len(calls), 2)
        self.assertNotIn("draft", self.claims.read_pending(self.execution)["fields"])
