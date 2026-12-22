"""Synthetic OAuth lifecycle tests; no real credentials or Google calls."""

import asyncio
import copy
import hashlib
import time
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet
from fastmcp import FastMCP
from fastmcp.server.auth.oauth_proxy.models import JTIMapping, RefreshTokenMetadata, UpstreamTokenSet
from fastmcp.server.auth.oauth_proxy.upstream import OAuthError
from google.cloud import firestore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from key_value.aio.wrappers.prefix_keys import PrefixKeysWrapper
from mcp.server.auth.provider import AccessToken, RefreshToken, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from scribeflow.cloud_oauth import (
    GrantRevoked, LocalRevocationGoogleProvider, RevocableFirestoreStore, UPSTREAM_COLLECTION,
)


class FakeFirestore:
    """Model committed versions and serialized transactions in one fake DB."""

    def __init__(self):
        self.docs = {}
        self.version = 0
        self.lock = asyncio.Lock()
        self.client = MagicMock(spec=firestore.AsyncClient)
        self.client.collection.side_effect = self.collection
        self.client.transaction.side_effect = lambda: SimpleNamespace(db=self, set=self.set)

    def collection(self, name):
        return SimpleNamespace(document=lambda key: self.document(name, key))

    def document(self, collection, key):
        identity = (collection, key)

        async def get(transaction=None):
            version, value = self.docs.get(identity, (None, None))
            return SimpleNamespace(update_time=version, exists=value is not None,
                                   to_dict=lambda: copy.deepcopy(value))

        async def set_value(value):
            self.set(SimpleNamespace(identity=identity), value)

        async def delete():
            self.docs.pop(identity, None)

        return SimpleNamespace(identity=identity, get=get, set=set_value, delete=delete)

    def set(self, ref, data):
        self.version += 1
        self.docs[ref.identity] = (self.version, copy.deepcopy(data))

    @staticmethod
    def transactional(fn):
        async def run(transaction):
            async with transaction.db.lock:
                return await fn(transaction)
        return run


class LocalOAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = FakeFirestore()
        self.transaction_patch = patch("scribeflow.cloud_oauth.firestore.async_transactional", self.db.transactional)
        self.transaction_patch.start()
        self.addCleanup(self.transaction_patch.stop)
        self.store = RevocableFirestoreStore(client=self.db.client)
        self.other_store = RevocableFirestoreStore(client=self.db.client)
        self.namespace = "synthetic-namespace"
        self.initialize_providers()

    def initialize_providers(self):
        self.encryption = Fernet.generate_key()
        self.auth = self.provider(self.store)
        self.other_auth = self.provider(self.other_store)
        self.auth.get_routes("/mcp")
        self.other_auth.get_routes("/mcp")

    async def raw_document(self, collection, key):
        _, raw = self.db.docs[(collection, key)]
        return raw

    def provider(self, store):
        encrypted = FernetEncryptionWrapper(key_value=PrefixKeysWrapper(store, self.namespace),
                                            fernet=Fernet(self.encryption))
        return LocalRevocationGoogleProvider(
            grant_store=store, namespace=self.namespace, client_id="fake-google-client",
            client_secret="synthetic-only", base_url="https://example.test",
            required_scopes=["openid"], valid_scopes=["openid"],
            jwt_signing_key=b"x" * 32, client_storage=encrypted,
        )

    async def seed(self, label, client_id):
        now = int(time.time())
        upstream = UpstreamTokenSet(upstream_token_id="grant-" + label,
            access_token="synthetic-access-" + label, refresh_token="synthetic-refresh-" + label,
            refresh_token_expires_at=now + 86400, expires_at=now + 7200, token_type="Bearer",
            scope="openid", client_id=client_id, created_at=now,
            raw_token_data={"refresh_token": "synthetic-refresh-" + label})
        access_jti, refresh_jti = "access-" + label, "refresh-" + label
        access = self.auth.jwt_issuer.issue_access_token(client_id=client_id, scopes=["openid"],
                                                        jti=access_jti, expires_in=7200)
        refresh = self.auth.jwt_issuer.issue_refresh_token(client_id=client_id, scopes=["openid"],
                                                          jti=refresh_jti, expires_in=86400)
        await self.auth._upstream_token_store.put(key=upstream.upstream_token_id, value=upstream, ttl=86400)
        for jti in (access_jti, refresh_jti):
            await self.auth._jti_mapping_store.put(key=jti, value=JTIMapping(
                jti=jti, upstream_token_id=upstream.upstream_token_id, created_at=now), ttl=86400)
        await self.auth._refresh_token_store.put(key=hashlib.sha256(refresh.encode()).hexdigest(),
            value=RefreshTokenMetadata(client_id=client_id, scopes=["openid"], expires_at=now+86400, created_at=now),
            ttl=86400)
        return upstream, access, RefreshToken(token=refresh, client_id=client_id, scopes=["openid"], expires_at=now+86400)

    @staticmethod
    def client(client_id):
        return OAuthClientInformationFull(client_id=client_id, redirect_uris=["https://host.test/callback"],
                                          token_endpoint_auth_method="none")

    @staticmethod
    def verifier(token):
        return AccessToken(token=token, client_id="same-google-subject", scopes=["openid"],
                           expires_at=int(time.time())+7200, claims={"sub": "same-google-subject"})

    async def test_atomic_tombstone_removes_credentials_and_prevents_resurrection(self):
        key = "test-grant"
        await self.store.put(key, {"encrypted": "synthetic"}, collection=UPSTREAM_COLLECTION, ttl=60)
        version = await self.store.grant_version(key)
        await self.other_store.put(key, {"encrypted": "rotated"}, collection=UPSTREAM_COLLECTION, ttl=60)
        self.assertFalse(await self.store.revoke_grant(key, expected_version=version))
        self.assertEqual(await self.store.get(key, collection=UPSTREAM_COLLECTION), {"encrypted": "rotated"})
        await self.store.put("unrelated", {"encrypted": "another grant"}, collection=UPSTREAM_COLLECTION, ttl=60)
        self.assertTrue(await self.store.revoke_grant(key))
        self.assertTrue(await self.other_store.revoke_grant(key))
        self.assertIsNone(await self.other_store.get(key, collection=UPSTREAM_COLLECTION))
        self.assertIsNone(await self.other_store.grant_version(key))
        raw = await self.raw_document(UPSTREAM_COLLECTION, key)
        self.assertEqual(set(raw), {"scribeflow_revoked", "delete_at"})
        self.assertGreater(raw["delete_at"], datetime.now(timezone.utc))
        with self.assertRaises(GrantRevoked):
            await self.other_store.put(key, {"encrypted": "stale refresh"}, collection=UPSTREAM_COLLECTION, ttl=60)
        with self.assertRaises(GrantRevoked):
            await self.other_store.put_many([key], [{"encrypted": "stale batch"}], collection=UPSTREAM_COLLECTION, ttl=60)
        self.assertEqual(await self.store.get("unrelated", collection=UPSTREAM_COLLECTION), {"encrypted": "another grant"})

    async def test_unused_credentials_expire_but_each_refresh_extends_them(self):
        key, day = "idle-grant", 86400
        await self.store.put(key, {"encrypted": "synthetic"}, collection=UPSTREAM_COLLECTION, ttl=365 * day)
        first = (await self.raw_document(UPSTREAM_COLLECTION, key))["delete_at"]
        self.assertAlmostEqual((first - datetime.now(timezone.utc)).total_seconds(), 90 * day, delta=60)
        await self.store.put(key, {"encrypted": "refreshed"}, collection=UPSTREAM_COLLECTION, ttl=365 * day)
        self.assertGreater((await self.raw_document(UPSTREAM_COLLECTION, key))["delete_at"], first)

    async def test_cleanup_failure_never_undoes_confirmed_revocation(self):
        key = "sf-oauth-v2-" + "a" * 64 + "__" + "b" * 43
        await self.store.put(key, {"encrypted": "synthetic"}, collection=UPSTREAM_COLLECTION, ttl=60)
        old_version = await self.store.grant_version(key)
        await self.other_store.put(key, {"encrypted": "newer"}, collection=UPSTREAM_COLLECTION, ttl=60)
        with patch.object(self.store, "_discard_connection_records", new=AsyncMock(side_effect=RuntimeError("synthetic failure"))) as cleanup:
            self.assertFalse(await self.store.revoke_grant(key, expected_version=old_version))
            cleanup.assert_not_awaited()
            with self.assertLogs("scribeflow.cloud_oauth", level="WARNING"):
                self.assertTrue(await self.store.revoke_grant(key))
            cleanup.assert_awaited_once_with(key)
        self.assertIsNone(await self.other_store.grant_version(key))
        self.assertIsNone(await self.other_store.get(key, collection=UPSTREAM_COLLECTION))

    async def test_legacy_write_after_revocation_is_denied_and_erased_again(self):
        key = self.auth._grant_key("old-writer")
        await self.store.put(key, {"encrypted": "old"}, collection=UPSTREAM_COLLECTION, ttl=60)
        await self.store.revoke_grant(key)
        marker = await self.raw_document(UPSTREAM_COLLECTION, self.store._denial_key(key))
        self.assertEqual(set(marker), {"scribeflow_revoked", "delete_at"})
        self.assertGreater((marker["delete_at"] - datetime.now(timezone.utc)).days, 364)
        # Bypass the subclass just as the old SDK did, using its old storage.
        await self.write_as_legacy(key, {"encrypted": "late legacy credentials"})
        with self.assertRaises(GrantRevoked):
            await self.other_store.put(key, {"encrypted": "late new refresh"}, collection=UPSTREAM_COLLECTION, ttl=60)
        self.assertIsNone(await self.other_store.grant_version(key))
        self.assertIsNone(await self.store.get(key, collection=UPSTREAM_COLLECTION))
        self.assertEqual(set(await self.raw_document(UPSTREAM_COLLECTION, key)), {"scribeflow_revoked", "delete_at"})
        # Even after the short-lived original tombstone is deleted by TTL,
        # the independent marker must reject a stale write.
        await self.store._grant_ref(key).delete()
        with self.assertRaises(GrantRevoked):
            await self.other_store.put(key, {"encrypted": "expired tombstone"}, collection=UPSTREAM_COLLECTION, ttl=60)

    async def write_as_legacy(self, key, value):
        from key_value.aio.stores.firestore import FirestoreStore
        old = FirestoreStore(client=self.db.client)
        old._serialization_adapter = self.store._serialization_adapter
        await old.put(key, value, collection=UPSTREAM_COLLECTION, ttl=60)

    async def test_local_revocation_http_ownership_and_other_host_preserved(self):
        import httpx2
        app = FastMCP("test", auth=self.auth).http_app(stateless_http=True)
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="https://example.test") as http:
                meta = (await http.get("/.well-known/oauth-authorization-server")).json()
                self.assertEqual(meta["revocation_endpoint"], "https://example.test/revoke")
                self.assertEqual(meta["revocation_endpoint_auth_methods_supported"], ["none"])
                self.assertIn("private_key_jwt", meta["token_endpoint_auth_methods_supported"])
                clients = []
                for label in ("host-a", "host-b"):
                    resp = await http.post("/register", json={"client_name": label,
                        "redirect_uris": ["https://host.test/callback"], "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"], "token_endpoint_auth_method": "none"})
                    self.assertEqual(resp.status_code, 201, resp.text)
                    clients.append(resp.json()["client_id"])
                a, b = clients
                ua, access_a, refresh_a = await self.seed("a", a)
                ub, access_b, refresh_b = await self.seed("b", b)
                with patch.object(self.auth._token_validator, "verify_token", side_effect=self.verifier), \
                     patch.object(self.other_auth._token_validator, "verify_token", side_effect=self.verifier), \
                     patch.object(self.auth, "_upstream_oauth_client", side_effect=AssertionError("no upstream revocation")):
                    self.assertIsNotNone(await self.other_auth.load_access_token(access_a))
                    from scribeflow.cloud_grant import CONNECTION_CLAIM
                    a_claims = (await self.other_auth.load_access_token(access_a)).claims
                    b_claims = (await self.other_auth.load_access_token(access_b)).claims
                    self.assertEqual(a_claims["sub"], b_claims["sub"])
                    self.assertEqual(a_claims[CONNECTION_CLAIM], self.auth._grant_key(ua.upstream_token_id))
                    self.assertEqual(b_claims[CONNECTION_CLAIM], self.auth._grant_key(ub.upstream_token_id))
                    self.assertNotEqual(a_claims[CONNECTION_CLAIM], b_claims[CONNECTION_CLAIM])
                    wrong = await http.post("/revoke", data={"client_id": b, "token": access_a})
                    self.assertEqual(wrong.status_code, 200, wrong.text)
                    wrong_refresh = await http.post("/revoke", data={"client_id": b, "token": refresh_a.token})
                    self.assertEqual(wrong_refresh.status_code, 200, wrong_refresh.text)
                    anonymous = await http.post("/revoke", data={"token": access_a})
                    self.assertEqual(anonymous.status_code, 401)
                    missing_token = await http.post("/revoke", data={"client_id": a})
                    self.assertEqual(missing_token.status_code, 400)
                    self.assertIsNotNone(await self.auth._upstream_token_store.get(key=ua.upstream_token_id))
                    result = await http.post("/revoke", data={"client_id": a, "token": access_a})
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertIsNone(await self.other_auth.load_access_token(access_a))
                    self.assertIsNone(await self.other_auth.load_refresh_token(self.client(a), refresh_a.token))
                    self.assertIsNotNone(await self.other_auth.load_access_token(access_b))
                    result = await http.post("/revoke", data={"client_id": b, "token": refresh_b.token,
                                                              "token_type_hint": "refresh_token"})
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertIsNone(await self.other_auth.load_access_token(access_b))
                    self.assertIsNone(await self.other_auth._upstream_token_store.get(key=ub.upstream_token_id))
                    repeated = await http.post("/revoke", data={"client_id": b, "token": refresh_b.token})
                    self.assertEqual(repeated.status_code, 200)

    async def test_confirmed_upstream_rejection_removes_only_rejected_connection(self):
        a, _, refresh = await self.seed("a", "host-a")
        b, _, _ = await self.seed("b", "host-b")

        @asynccontextmanager
        async def oauth_client():
            yield SimpleNamespace(refresh_token=AsyncMock(side_effect=OAuthError(error="invalid_grant")))

        with patch.object(self.auth, "_upstream_oauth_client", oauth_client):
            with self.assertRaises(TokenError):
                await self.auth.exchange_refresh_token(self.client("host-a"), refresh, ["openid"])
        self.assertIsNone(await self.other_auth._upstream_token_store.get(key=a.upstream_token_id))
        self.assertIsNotNone(await self.other_auth._upstream_token_store.get(key=b.upstream_token_id))

    async def test_existing_grant_refresh_rotation_and_independent_same_client_session(self):
        upstream, access, refresh = await self.seed("first", "same-host-client")
        second, access_second, _ = await self.seed("second", "same-host-client")

        @asynccontextmanager
        async def successful_refresh():
            yield SimpleNamespace(refresh_token=AsyncMock(return_value={
                "access_token": "synthetic-rotated-access", "refresh_token": "synthetic-rotated-refresh",
                "expires_in": 3600, "scope": "openid",
            }))

        with patch.object(self.auth, "_upstream_oauth_client", successful_refresh):
            rotated = await self.auth.exchange_refresh_token(self.client("same-host-client"), refresh, ["openid"])
        self.assertIsNone(await self.other_auth.load_refresh_token(self.client("same-host-client"), refresh.token))
        new_refresh = await self.other_auth.load_refresh_token(self.client("same-host-client"), rotated.refresh_token)
        self.assertIsNotNone(new_refresh)
        self.assertEqual((await self.other_auth._upstream_token_store.get(key=upstream.upstream_token_id)).refresh_token,
                         "synthetic-rotated-refresh")
        with patch.object(self.other_auth._token_validator, "verify_token", side_effect=self.verifier):
            self.assertIsNotNone(await self.other_auth.load_access_token(rotated.access_token))
            await self.auth.revoke_token(new_refresh)
            self.assertIsNone(await self.other_auth.load_access_token(access))
            self.assertIsNone(await self.other_auth.load_access_token(rotated.access_token))
            self.assertIsNotNone(await self.other_auth.load_access_token(access_second))
        self.assertIsNotNone(await self.other_auth._upstream_token_store.get(key=second.upstream_token_id))

    async def test_transient_error_and_stale_invalid_grant_keep_live_credentials(self):
        a, _, refresh = await self.seed("a", "host-a")

        @asynccontextmanager
        async def transient():
            yield SimpleNamespace(refresh_token=AsyncMock(side_effect=OAuthError(error="temporarily_unavailable")))

        with patch.object(self.auth, "_upstream_oauth_client", transient):
            with self.assertRaises(OAuthError):
                await self.auth.exchange_refresh_token(self.client("host-a"), refresh, ["openid"])
        self.assertIsNotNone(await self.other_auth._upstream_token_store.get(key=a.upstream_token_id))

        async def rotate(**kwargs):
            await self.other_auth._upstream_token_store.put(key=a.upstream_token_id,
                value=a.model_copy(update={"refresh_token": "rotated-synthetic-token"}), ttl=86400)
            raise OAuthError(error="invalid_grant")

        @asynccontextmanager
        async def stale():
            yield SimpleNamespace(refresh_token=rotate)

        with patch.object(self.auth, "_upstream_oauth_client", stale):
            with self.assertRaises(TokenError):
                await self.auth.exchange_refresh_token(self.client("host-a"), refresh, ["openid"])
        current = await self.other_auth._upstream_token_store.get(key=a.upstream_token_id)
        self.assertEqual(current.refresh_token, "rotated-synthetic-token")

    async def test_transparent_refresh_rejection_and_revocation_race(self):
        a, _, _ = await self.seed("a", "host-a")

        @asynccontextmanager
        async def reject():
            yield SimpleNamespace(refresh_token=AsyncMock(side_effect=OAuthError(error="invalid_grant")))

        with patch.object(self.auth, "_upstream_oauth_client", reject):
            with self.assertRaises(OAuthError):
                await self.auth._try_transparent_refresh(a)
        self.assertIsNone(await self.other_auth._upstream_token_store.get(key=a.upstream_token_id))

        b, _, refresh = await self.seed("b", "host-b")

        async def in_flight(**kwargs):
            await self.other_auth.revoke_token(refresh)
            return {"access_token": "new-synthetic-token", "expires_in": 3600}

        @asynccontextmanager
        async def racing():
            yield SimpleNamespace(refresh_token=in_flight)

        with patch.object(self.auth, "_upstream_oauth_client", racing):
            with self.assertRaises(GrantRevoked):
                await self.auth._try_transparent_refresh(b)
        self.assertIsNone(await self.other_auth._upstream_token_store.get(key=b.upstream_token_id))
