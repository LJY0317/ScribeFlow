"""Opt-in integration tests against Google's isolated local Firestore emulator.

Never connect to a real GCP project or reuse actual credentials. Run the same
OAuth scenarios as the in-memory suite using two independent SDK clients and
the production serializer/namespace layout. Google OAuth itself is mocked.
"""

import asyncio
import os
import re
import time
import unittest
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
from key_value.aio.stores.firestore import FirestoreStore
from fastmcp.server.auth.providers.google import GoogleProvider
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

import test_cloud_oauth as scenarios
from scribeflow.cloud_dedup import DATABASE
from scribeflow.cloud_gateway import _oauth_namespace, _oauth_store, _isolate_oauth_store
from scribeflow.cloud_oauth import GrantRevoked, UPSTREAM_COLLECTION
from cryptography.fernet import Fernet


@unittest.skipUnless(os.environ.get("SCRIBEFLOW_FIRESTORE_EMULATOR_TESTS") == "1",
                     "requires opt-in isolated Firestore emulator")
class FirestoreEmulatorTests(scenarios.LocalOAuthTests):
    async def asyncSetUp(self):
        host = os.environ.get("FIRESTORE_EMULATOR_HOST", "")
        if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", host):
            raise RuntimeError("Tests require a loopback-only FIRESTORE_EMULATOR_HOST")
        self.project = "demo-sf-oauth-" + uuid.uuid4().hex[:12]
        self.store = _oauth_store(self.project)
        self.other_store = _oauth_store(self.project)
        for store in (self.store, self.other_store):
            self.assertEqual(store._client._emulator_host, host)
            self.assertIsInstance(store._client._credentials, AnonymousCredentials)
            self.assertEqual(store._client.project, self.project)
            self.assertEqual(store._client._database, DATABASE)
            self.addAsyncCleanup(self.close_transport, store._client)
        self.namespace = _oauth_namespace("fake-google-client", "https://example.test")
        self.initialize_providers()

    @staticmethod
    async def close_transport(client):
        transport = getattr(client, "_transport", None)
        if transport is not None:
            await transport.grpc_channel.close()

    async def raw_document(self, collection, key):
        return (await self.store._client.collection(collection).document(key).get()).to_dict()

    async def test_worker_rest_checkpoint_matches_real_emulator_grant_layout(self):
        import requests
        from scribeflow.cloud_grant import GrantCheckpoint, ConnectionRevoked

        first = self.auth._grant_key("a" * 43)
        second = self.auth._grant_key("b" * 43)
        for key in (first, second):
            await self.store.put(key, {"encrypted": "synthetic-only"}, collection=UPSTREAM_COLLECTION, ttl=3600)
        with requests.Session() as session:
            # Replace the endpoint only inside this isolated emulator fixture.
            # No credentials, public network or real project are involved.
            def checkpoint(key):
                check = GrantCheckpoint(self.project, session, key)
                check.url = check.url.replace("https://firestore.googleapis.com", "http://" + os.environ["FIRESTORE_EMULATOR_HOST"])
                return check
            a, b = checkpoint(first), checkpoint(second)
            await asyncio.to_thread(a)
            await asyncio.to_thread(b)
            fields = await asyncio.to_thread(a._read, a.key)
            self.assertEqual(set(fields), {"delete_at"})
            await self.store.revoke_grant(first)
            with self.assertRaises(ConnectionRevoked):
                await asyncio.to_thread(a)
            await asyncio.to_thread(b)
            await self.write_as_legacy(first, {"encrypted": "stale synthetic-only"})
            with self.assertRaises(ConnectionRevoked):
                await asyncio.to_thread(a)

    async def test_rest_claim_commit_enforces_versions_and_releases_only_current_lock(self):
        import requests
        from scribeflow.cloud_dedup import FirestoreJobClaims

        endpoint = "http://" + os.environ["FIRESTORE_EMULATOR_HOST"]
        with requests.Session() as session:
            claims = FirestoreJobClaims(self.project, session)
            claims.documents_url = claims.documents_url.replace("https://firestore.googleapis.com", endpoint)
            claims.collection_url = claims.collection_url.replace("https://firestore.googleapis.com", endpoint)
            def check():
                key = "test-claim"
                now = int(time.time())
                first = claims.create(key, now, owner="first")
                self.assertIsNotNone(first)
                self.assertIsNone(claims.create(key, now, owner="other"))
                operation = "projects/demo/locations/local/operations/synthetic"
                claims.publish(key, first, operation)
                published = claims.read(key)
                self.assertEqual(published["fields"]["operation"]["stringValue"], operation)
                self.assertFalse(claims.delete(key, first))
                self.assertIsNone(claims.reset(key, first, now + 1, owner="stale"))
                with self.assertRaises(RuntimeError):
                    claims.publish(key, first, "stale-operation")
                second = claims.reset(key, published, now + 2, owner="second")
                self.assertIsNotNone(second)
                self.assertEqual(claims.read(key)["updateTime"], second["updateTime"])
                self.assertEqual(claims.read(key)["fields"], second["fields"])
                self.assertFalse(claims.delete(key, published))
                self.assertTrue(claims.delete(key, second))
                self.assertIsNone(claims.read(key))
            await asyncio.to_thread(check)

    async def test_revocation_discards_only_selected_connection_draft(self):
        import requests
        from scribeflow.cloud_grant import GrantCheckpoint, ConnectionRevoked
        from scribeflow.cloud_dedup import FirestoreJobClaims
        from scribeflow.cloud_publication import CloudPublicationStore, CONNECTION_FIELD, resume_publication
        from scribeflow.drive_transcription import PublicationDraft

        first, second = (self.auth._grant_key(c * 43) for c in ("a", "b"))
        for key in (first, second):
            await self.store.put(key, {"encrypted": "synthetic-only"}, collection=UPSTREAM_COLLECTION, ttl=3600)
        draft = PublicationDraft(source={"id": "audio-id", "title": "recording.m4a", "parentId": "folder-id", "etag": "v1"},
            source_sha="a" * 64, desired="recording.txt", selected=None, old_sha=None,
            data=b"synthetic transcript", output_format="txt", model="gpt-transcribe", previous_model=None,
            replace_existing=False)
        endpoint = "http://" + os.environ["FIRESTORE_EMULATOR_HOST"]
        with requests.Session() as session, patch.dict(os.environ, {"SCRIBEFLOW_DRIVE_JOB_KEY": Fernet.generate_key().decode()}):
            claims = FirestoreJobClaims(self.project, session)
            claims.documents_url = claims.documents_url.replace("https://firestore.googleapis.com", endpoint)
            claims.collection_url = claims.collection_url.replace("https://firestore.googleapis.com", endpoint)
            def store(key):
                guard = GrantCheckpoint(self.project, session, key)
                guard.url = guard.url.replace("https://firestore.googleapis.com", endpoint)
                return CloudPublicationStore(claims, connection_grant=key, authorization_check=guard)
            a, b = store(first), store(second)
            for execution, publication in (("execution-a", a), ("execution-b", b)):
                await asyncio.to_thread(publication.begin, execution, "same-owner", "txt")
                await asyncio.to_thread(publication.stage, execution, "same-owner", draft)
            stale = await asyncio.to_thread(claims.read_pending, "execution-a")
            receipt = {"result": "created", "transcript_file_id": "synthetic-output"}
            for execution, publication in (("finished-a", a), ("finished-b", b)):
                await asyncio.to_thread(claims.write_result, execution, "same-owner", receipt, connection=publication.binding)
                await asyncio.to_thread(publication.begin, execution, "same-owner", "txt")
                done = await asyncio.to_thread(publication.stage, execution, "same-owner", draft)
                self.assertIsNotNone(await asyncio.to_thread(
                    publication.transition, execution, done, "done", {"ok": True, "status": "created"}))
            await self.store.revoke_grant(first)
            for read in (claims.read_result, claims.read_pending):
                self.assertIsNone(await asyncio.to_thread(read, "finished-a"))
                self.assertIsNotNone(await asyncio.to_thread(read, "finished-b"))
            a_doc = await asyncio.to_thread(claims.read_pending, "execution-a")
            b_doc = await asyncio.to_thread(claims.read_pending, "execution-b")
            self.assertEqual(a_doc["fields"]["state"]["stringValue"], "revoked")
            self.assertNotIn("draft", a_doc["fields"])
            self.assertNotIn(CONNECTION_FIELD, a_doc["fields"])
            self.assertEqual(a_doc["fields"]["expires_at"], stale["fields"]["expires_at"])
            self.assertIn("draft", b_doc["fields"])
            self.assertEqual(await asyncio.to_thread(b.load, b_doc, "execution-b", "same-owner"), draft)
            self.assertIsNone(await asyncio.to_thread(a.transition, "execution-a", stale, "ready"))
            with self.assertRaises(ConnectionRevoked):
                await asyncio.to_thread(a.authorization_check)
            outcome = await asyncio.to_thread(resume_publication, b, "execution-a", "same-owner", object())
            self.assertEqual(outcome["status"], "publication_revoked")
            self.assertTrue(outcome["publication_recovery_only"])

    async def write_as_legacy(self, key, value):
        client = firestore.AsyncClient(project=self.project, database=DATABASE, credentials=AnonymousCredentials())
        self.addAsyncCleanup(self.close_transport, client)
        old = FirestoreStore(client=client)
        old._serialization_adapter = self.store._serialization_adapter
        await old.put(key, value, collection=UPSTREAM_COLLECTION, ttl=60)

    async def test_legacy_provider_records_are_compatible_and_revoked_tokens_stay_inert(self):
        # Recreate the pre-upgrade encrypted Firestore storage and SDK token
        # model in the same namespace, without using any actual Google token.
        legacy_client = firestore.AsyncClient(project=self.project, database=DATABASE,
                                              credentials=AnonymousCredentials())
        self.addAsyncCleanup(self.close_transport, legacy_client)
        legacy_store = FirestoreStore(client=legacy_client)
        legacy_store._serialization_adapter = self.store._serialization_adapter
        legacy_auth = GoogleProvider(client_id="fake-google-client", client_secret="synthetic-only",
            base_url="https://example.test", required_scopes=["openid"], valid_scopes=["openid"],
            jwt_signing_key=b"x" * 32, client_storage=FernetEncryptionWrapper(
                key_value=_isolate_oauth_store(legacy_store, "fake-google-client", "https://example.test"),
                fernet=Fernet(self.encryption)))
        legacy_auth.get_routes("/mcp")
        current_auth = self.auth
        self.auth = legacy_auth
        try:
            upstream, access, refresh = await self.seed("legacy", "host-a")
        finally:
            self.auth = current_auth
        key = self.auth._grant_key(upstream.upstream_token_id)
        raw = await self.raw_document(UPSTREAM_COLLECTION, key)
        self.assertIn("delete_at", raw)
        self.assertNotIn(upstream.refresh_token, str(raw))
        with patch.object(self.auth._token_validator, "verify_token", side_effect=self.verifier):
            self.assertIsNotNone(await self.auth.load_access_token(access))
            self.assertIsNotNone(await self.auth.load_refresh_token(self.client("host-a"), refresh.token))
        await self.auth.revoke_token(refresh)
        # A legacy revision may not decode the tombstone, but it must fail
        # closed when loading an old access token (no Google network call).
        with patch.object(legacy_auth._token_validator, "verify_token", side_effect=AssertionError("revoked token used")):
            self.assertIsNone(await legacy_auth.load_access_token(access))
        self.assertEqual(set(await self.raw_document(UPSTREAM_COLLECTION, key)), {"scribeflow_revoked", "delete_at"})

    async def test_concurrent_transactions_cannot_resurrect_revoked_record(self):
        key = self.auth._grant_key("transaction-contention")
        await self.store.put(key, {"encrypted": "synthetic"}, collection=UPSTREAM_COLLECTION, ttl=60)
        results = await asyncio.gather(
            self.store.revoke_grant(key),
            self.other_store.put(key, {"encrypted": "simultaneous-refresh"}, collection=UPSTREAM_COLLECTION, ttl=60),
            return_exceptions=True,
        )
        self.assertIs(results[0], True)
        self.assertTrue(results[1] is None or isinstance(results[1], GrantRevoked), repr(results[1]))
        self.assertIsNone(await self.other_store.get(key, collection=UPSTREAM_COLLECTION))
        self.assertEqual(set(await self.raw_document(UPSTREAM_COLLECTION, key)), {"scribeflow_revoked", "delete_at"})
