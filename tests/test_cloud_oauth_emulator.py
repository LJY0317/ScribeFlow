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
