"""Connection-local OAuth revocation; never revoke a shared Google grant.

The FastMCP version in uv.lock uses one upstream token set per authorization
and rotates downstream JWT references to it. Invalidate that set atomically,
including refresh writes from other Cloud Run instances. Google account-wide
revocation notifications and host-side disconnects that send no request are
separate lifecycle problems; this module does not claim to handle them.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone

from fastmcp.server.auth.oauth_proxy.revocation import RevocationProvider
from fastmcp.server.auth.oauth_proxy.upstream import OAuthError
from fastmcp.server.auth.providers.google import GoogleProvider
from google.cloud import firestore
from joserfc.errors import JoseError
from key_value.aio._utils.compound import prefix_key
from key_value.aio.stores.firestore import FirestoreStore
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.provider import AccessToken, RefreshToken, TokenError
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.shared.inbound import MCP_PROTOCOL_VERSION_HEADER
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, request_response
from .cloud_grant import CONNECTION_CLAIM, UPSTREAM_COLLECTION, REVOKED_FIELD as _REVOKED, denial_key, valid_grant_key

logger = logging.getLogger(__name__)


# Longer than every in-flight Gateway request. Uses the existing native TTL
# policy; the marker contains no tokens, profile, email or Drive data.
_TOMBSTONE_TTL = timedelta(days=1)
# A disjoint marker survives an unguarded legacy writer replacing the original
# grant document. Keep it past the normal one-year downstream refresh lifetime
# and the stored grant's expiry. Reuse the existing collection/TTL policy.
_DENIAL_TTL = timedelta(days=366)
# A host can disconnect without telling this server. Active connections rewrite
# their record on every token refresh, so only abandoned credentials expire.
_IDLE_TTL = timedelta(days=90)


_CLEANUP_LIMIT = 1000  # far above one connection's seven-day receipts


class GrantRevoked(PermissionError):
    """A concurrent refresh may not recreate a revoked connection."""


class RevocableFirestoreStore(FirestoreStore):
    """Preserve existing encrypted record layout and TTL; guard one collection.

    Firestore transactions serialize token-set writes with revocation across
    instances. A revoked record is replaced, not merged, so all encrypted
    access/refresh token contents are removed in the same commit.
    """

    def _grant_ref(self, key):
        collection, key = self._sanitize_collection_and_key(UPSTREAM_COLLECTION, key)
        return self._client.collection(collection).document(key)

    @staticmethod
    def _denial_key(key):
        # Real grant keys start with their OAuth namespace, never this prefix.
        return denial_key(key)

    async def _live_snapshot(self, key):
        snapshot = await self._grant_ref(key).get()
        data = snapshot.to_dict()
        if not data or data.get(_REVOKED):
            return None
        if (await self._grant_ref(self._denial_key(key)).get()).exists:
            # A legacy process may have written over the original tombstone.
            # Never expose the revived credentials; erase them again atomically.
            await self.revoke_grant(key)
            return None
        return snapshot

    async def grant_version(self, key):
        await self.setup_collection(collection=UPSTREAM_COLLECTION)
        snapshot = await self._live_snapshot(key)
        return snapshot.update_time if snapshot else None

    async def revoke_grant(self, key, *, expected_version=None):
        """Expected version is required for automatic invalid_grant cleanup.

        Explicit local revocation is unconditional for the selected token set.
        A stale upstream rejection must not invalidate another process's refresh.
        """
        await self.setup_collection(collection=UPSTREAM_COLLECTION)
        ref = self._grant_ref(key)
        denial = self._grant_ref(self._denial_key(key))

        @firestore.async_transactional
        async def revoke(transaction):
            snap = await ref.get(transaction=transaction)
            data = snap.to_dict()
            if expected_version is not None and (not data or snap.update_time != expected_version):
                return False
            marker = (await denial.get(transaction=transaction)).to_dict()
            now = datetime.now(timezone.utc)
            expiry = (data or {}).get("delete_at")
            marker_expiry = (marker or {}).get("delete_at")
            if not marker:
                marker_expiry = max(now + _DENIAL_TTL, expiry + _TOMBSTONE_TTL) if isinstance(expiry, datetime) else now + _DENIAL_TTL
                transaction.set(denial, {_REVOKED: True, "delete_at": marker_expiry})
            elif isinstance(expiry, datetime) and isinstance(marker_expiry, datetime) and expiry >= marker_expiry:
                transaction.set(denial, {_REVOKED: True, "delete_at": expiry + _TOMBSTONE_TTL})
            if not data or not data.get(_REVOKED):
                transaction.set(ref, {_REVOKED: True, "delete_at": now + _TOMBSTONE_TTL})
            return True

        revoked = await revoke(self._client.transaction())
        if revoked and valid_grant_key(key):
            # Authorization is already denied. A failed cleanup must not undo
            # revocation; bounded ciphertext expiry remains the fallback.
            try:
                await self._discard_connection_records(key)
            except Exception as exc:
                logger.warning("Revoked connection cleanup incomplete (%s)", type(exc).__name__)
        return revoked

    async def _discard_connection_records(self, key):
        from google.api_core.exceptions import Aborted, FailedPrecondition, NotFound
        from .cloud_dedup import COLLECTION
        from .cloud_publication import CONNECTION_FIELD

        binding = denial_key(key)
        # No transcript body or ciphertext is read. Delete the selected
        # connection's finished receipts; keep only a minimal marker for an
        # unfinished paid job so that it cannot be started twice.
        query = self._client.collection(COLLECTION).where(
            filter=firestore.FieldFilter(CONNECTION_FIELD, "==", binding)
        ).select([CONNECTION_FIELD, "state"]).limit(_CLEANUP_LIMIT)
        count = 0
        async for snapshot in query.stream(timeout=15):
            count += 1
            ref = snapshot.reference
            for _ in range(3):
                fields = snapshot.to_dict() or {}
                if fields.get(CONNECTION_FIELD) != binding:
                    break
                unchanged = self._client.write_option(last_update_time=snapshot.update_time)
                try:
                    if fields.get("state") in (None, "done"):
                        await ref.delete(option=unchanged, timeout=10)
                    else:
                        await ref.update({"state": "revoked", "draft": firestore.DELETE_FIELD,
                                          CONNECTION_FIELD: firestore.DELETE_FIELD}, option=unchanged, timeout=10)
                    break
                except NotFound:
                    break
                except (Aborted, FailedPrecondition):
                    snapshot = await ref.get(field_paths=[CONNECTION_FIELD, "state"], timeout=10)
            else:
                logger.warning("Revoked connection cleanup raced; relying on record expiry")
        if count == _CLEANUP_LIMIT:
            logger.warning("Revoked connection cleanup reached its bounded scan limit")

    async def _get_managed_entry(self, *, key, collection=None):
        if collection != UPSTREAM_COLLECTION:
            return await super()._get_managed_entry(key=key, collection=collection)
        snapshot = await self._live_snapshot(key)
        return self._serialization_adapter.load_dict(snapshot.to_dict()) if snapshot else None

    async def _get_managed_entries(self, *, collection, keys):
        if collection != UPSTREAM_COLLECTION:
            return await super()._get_managed_entries(collection=collection, keys=keys)
        return [await self._get_managed_entry(key=key, collection=collection) for key in keys]

    async def _put_managed_entry(self, *, key, managed_entry, collection=None):
        if collection != UPSTREAM_COLLECTION:
            return await super()._put_managed_entry(key=key, managed_entry=managed_entry, collection=collection)
        ref = self._grant_ref(key)
        denial = self._grant_ref(self._denial_key(key))
        data = self._serialization_adapter.dump_dict(entry=managed_entry)
        idle_expiry = datetime.now(timezone.utc) + _IDLE_TTL
        data["delete_at"] = min(data.get("delete_at") or idle_expiry, idle_expiry)

        @firestore.async_transactional
        async def write(transaction):
            existing = (await ref.get(transaction=transaction)).to_dict()
            marker = await denial.get(transaction=transaction)
            if marker.exists or (existing and existing.get(_REVOKED)):
                raise GrantRevoked("Connection authorization has ended")
            transaction.set(ref, data)

        await write(self._client.transaction())

    async def _put_managed_entries(self, *, collection, keys, managed_entries, **kwargs):
        if collection != UPSTREAM_COLLECTION:
            return await super()._put_managed_entries(collection=collection, keys=keys,
                                                      managed_entries=managed_entries, **kwargs)
        for key, entry in zip(keys, managed_entries, strict=True):
            await self._put_managed_entry(key=key, managed_entry=entry, collection=collection)

    async def _delete_managed_entry(self, *, key, collection=None):
        if collection != UPSTREAM_COLLECTION:
            return await super()._delete_managed_entry(key=key, collection=collection)
        return await self.revoke_grant(key)

    async def _delete_managed_entries(self, *, keys, collection):
        if collection != UPSTREAM_COLLECTION:
            return await super()._delete_managed_entries(keys=keys, collection=collection)
        return sum([await self.revoke_grant(key) for key in keys])


class _LocalRevocationProvider(RevocationProvider):
    """RFC 7009 handler must keep the signed *downstream* JWT, not Google token.

    Local revocation works even if Google rejects the old access token. The
    SDK endpoint still authenticates the client and compares its client ID.
    """

    async def load_access_token(self, token):
        ref = await self._proxy._connection_ref(token, "access")
        if ref is None:
            return None
        payload, _ = ref
        return AccessToken(token=token, client_id=payload["client_id"],
                           scopes=payload.get("scope", "").split(), expires_at=payload["exp"])

    async def load_refresh_token(self, client, refresh_token):
        # Use the SDK's original metadata/ownership check even on repeated
        # revocation requests where the upstream credentials are already gone.
        token = await GoogleProvider.load_refresh_token(self._proxy, client, refresh_token)
        if token is None or await self._proxy._connection_ref(refresh_token, "refresh", client.client_id) is None:
            return None
        return token


class LocalRevocationGoogleProvider(GoogleProvider):
    """Revoke only the selected downstream authorization, not other hosts."""

    def __init__(self, *, grant_store, namespace, **kwargs):
        super().__init__(**kwargs)
        self._grant_store = grant_store
        self._grant_namespace = namespace
        # The Google provider leaves the upstream revocation endpoint unset.
        # Enable the standard *local* endpoint without configuring that URL.
        self.revocation_options = RevocationOptions(enabled=True)

    def _grant_key(self, upstream_id):
        return prefix_key(upstream_id, self._grant_namespace)

    async def _connection_ref(self, token, use, client_id=None):
        try:
            payload = self.jwt_issuer.verify_token(token, expected_token_use=use)
            if not payload.get("client_id") or not payload.get("jti"):
                return None
            if client_id is not None and payload["client_id"] != client_id:
                return None
        except (JoseError, ValueError, KeyError, TypeError):
            return None
        mapping = await self._jti_mapping_store.get(key=payload["jti"])
        return (payload, mapping.upstream_token_id) if mapping else None

    async def _forget_presented_token(self, token, payload):
        if isinstance(token, RefreshToken):
            await self._refresh_token_store.delete(key=hashlib.sha256(token.token.encode()).hexdigest())
        await self._jti_mapping_store.delete(key=payload["jti"])

    async def revoke_token(self, token):
        use = "refresh" if isinstance(token, RefreshToken) else "access"
        ref = await self._connection_ref(token.token, use, token.client_id)
        if ref is None:
            return
        payload, upstream_id = ref
        await self._grant_store.revoke_grant(self._grant_key(upstream_id))
        await self._forget_presented_token(token, payload)
        # No call to Google /revoke; other authorizations remain intact.

    async def load_access_token(self, token):
        validated = await super().load_access_token(token)
        if validated is None:
            return None
        ref = await self._connection_ref(token, "access")
        if ref is None or await self._grant_store.grant_version(self._grant_key(ref[1])) is None:
            return None
        # Derived only from the verified downstream JWT/JTI, not tool input.
        return validated.model_copy(update={"claims": {**(validated.claims or {}),
            CONNECTION_CLAIM: self._grant_key(ref[1])}})

    async def load_refresh_token(self, client, refresh_token):
        token = await super().load_refresh_token(client, refresh_token)
        if token is None:
            return None
        ref = await self._connection_ref(refresh_token, "refresh", client.client_id)
        if ref is None or await self._grant_store.grant_version(self._grant_key(ref[1])) is None:
            return None
        return token

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        ref = await self._connection_ref(refresh_token.token, "refresh", client.client_id)
        if ref is None:
            raise TokenError("invalid_grant", "Connection authorization has ended")
        payload, upstream_id = ref
        key = self._grant_key(upstream_id)
        version = await self._grant_store.grant_version(key)
        if version is None:
            raise TokenError("invalid_grant", "Connection authorization has ended")
        try:
            result = await super().exchange_refresh_token(client, refresh_token, scopes)
        except TokenError as exc:
            # The SDK wraps an explicit upstream OAuth invalid_grant in
            # TokenError. Other local errors or transient failures are not proof.
            if isinstance(exc.__cause__, OAuthError) and exc.__cause__.error == "invalid_grant":
                if await self._grant_store.revoke_grant(key, expected_version=version):
                    await self._forget_presented_token(refresh_token, payload)
            raise
        except GrantRevoked:
            raise TokenError("invalid_grant", "Connection authorization has ended") from None
        if await self._grant_store.grant_version(key) is None:
            raise TokenError("invalid_grant", "Connection authorization has ended")
        return result

    async def _try_transparent_refresh(self, upstream_token_set):
        upstream_id = upstream_token_set.upstream_token_id
        key = self._grant_key(upstream_id)
        version = await self._grant_store.grant_version(key)
        current = await self._upstream_token_store.get(key=upstream_id)
        if version is None or current is None:
            raise GrantRevoked("Connection authorization has ended")
        if current.refresh_token != upstream_token_set.refresh_token:
            # Another instance rotated it; never delete the newer connection.
            return current
        try:
            return await super()._try_transparent_refresh(upstream_token_set)
        except OAuthError as exc:
            if exc.error == "invalid_grant":
                await self._grant_store.revoke_grant(key, expected_version=version)
            raise

    async def _handle_local_revocation(self, request):
        """RFC 7009 for registered public clients, using the SDK authenticator.

        The installed SDK's RevocationRequest model incorrectly requires a
        client_secret field even for public clients. Do not require a fake
        secret or weaken the ownership gate to work around it.
        """
        headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
        provider = _LocalRevocationProvider(self)
        try:
            client = await ClientAuthenticator(provider).authenticate_request(request)
        except AuthenticationError:
            return JSONResponse({"error": "unauthorized_client"}, status_code=401, headers=headers)
        if client.token_endpoint_auth_method != "none":
            return JSONResponse({"error": "unauthorized_client"}, status_code=401, headers=headers)
        form = await request.form()
        value = form.get("token")
        if not isinstance(value, str) or not value:
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        loaders = [provider.load_access_token, lambda raw: provider.load_refresh_token(client, raw)]
        if form.get("token_type_hint") == "refresh_token":
            loaders.reverse()
        for load in loaders:
            token = await load(value)
            if token is not None:
                if token.client_id == client.client_id:
                    await provider.revoke_token(token)
                break
        # RFC 7009: unknown, already-revoked and other-client tokens do not
        # disclose whether a connection exists. Storage failures propagate.
        return Response(status_code=200, headers=headers)

    def get_routes(self, mcp_path=None):
        routes = super().get_routes(mcp_path)
        local_revoke = Route("/revoke", methods=["POST", "OPTIONS"], endpoint=CORSMiddleware(
            RequestBodyLimitMiddleware(request_response(self._handle_local_revocation), DEFAULT_MAX_REQUEST_BODY_SIZE),
            allow_origins=["*"], allow_methods=["POST", "OPTIONS"], allow_headers=[MCP_PROTOCOL_VERSION_HEADER]))
        # Support registered public clients, not private_key_jwt revocation.
        # Advertise precisely that method while
        # retaining the existing DCR/CIMD authorization/token metadata.
        metadata = build_metadata(self.base_url, self.service_documentation_url,
                                  self.client_registration_options or ClientRegistrationOptions(),
                                  self.revocation_options)
        metadata.issuer = self.issuer_url
        metadata.authorization_response_iss_parameter_supported = True
        metadata.token_endpoint_auth_methods_supported = ["none"]
        if self._cimd_manager is not None:
            metadata.client_id_metadata_document_supported = True
            metadata.token_endpoint_auth_methods_supported.append("private_key_jwt")
        metadata.revocation_endpoint_auth_methods_supported = ["none"]
        handler = MetadataHandler(metadata)
        return [local_revoke if route.path == "/revoke" else
                Route(path=route.path, endpoint=cors_middleware(handler.handle, ["GET", "OPTIONS"]),
                      methods=route.methods or ["GET", "OPTIONS"], name=route.name,
                      include_in_schema=route.include_in_schema)
                if route.path.startswith("/.well-known/oauth-authorization-server") else route
                for route in routes]
