"""OAuth boundary checks; no Google credentials or network requests are needed."""

import asyncio
import json
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scribeflow.cloud_gateway import _require_owner, create_server


class CloudGatewayTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "SCRIBEFLOW_MCP_URL": "https://scribeflow-mcp-123.asia-northeast3.run.app",
            "SCRIBEFLOW_GOOGLE_EMAIL": "owner@example.com",
            "SCRIBEFLOW_GOOGLE_CLIENT_ID": "test.apps.googleusercontent.com",
            "SCRIBEFLOW_GOOGLE_CLIENT_SECRET": "test-secret",
            "SCRIBEFLOW_OAUTH_SEED": "s" * 64,
            "GOOGLE_CLOUD_PROJECT": "sample-cloud-project",
            "SCRIBEFLOW_DRIVE_JOB_KEY": "set-for-test",
        }

    def server(self, **settings):
        from key_value.aio.stores.memory import MemoryStore
        with patch.dict(os.environ, {**self.settings, **settings}, clear=True):
            with patch("scribeflow.cloud_gateway.CloudRunJobs"):
                with patch("scribeflow.cloud_gateway._oauth_store",
                           side_effect=lambda project: MemoryStore()):
                    return create_server()

    def test_provider_refusals_are_explained_in_words(self):
        from scribeflow.cloud_gateway import _explain_progress
        refusals = [{"provider": "OpenAI", "reason": "credits_exhausted"}]
        switched = _explain_progress({"status": "completed", "result": "created", "provider_refusals": refusals})["note"]
        self.assertIn("OpenAI was unavailable because its prepaid credits are used up", switched)
        self.assertIn("switched to another provider", switched)
        failed = _explain_progress({"status": "failed", "error_code": "providers_unavailable", "provider_refusals": refusals})["note"]
        self.assertIn("No transcript was made", failed)

    def test_tools_name_the_configured_provider(self):
        for model, provider in (("gpt-transcribe", "OpenAI"), ("gemini-3.5-transcribe", "Google")):
            tools = {tool.name: tool for tool in asyncio.run(self.server(SCRIBEFLOW_TRANSCRIPTION_MODEL=model).list_tools())}
            for name in ("transcribe_audio", "retranscribe_audio"):
                self.assertIn(f"{model}: {provider} receives the audio", tools[name].description)

    def test_oauth_storage_adds_native_expiry_without_changing_sdk_format(self):
        from datetime import datetime, timezone
        from scribeflow.cloud_gateway import _oauth_store
        from key_value.aio._utils.managed_entry import ManagedEntry
        with patch("scribeflow.cloud_oauth.RevocableFirestoreStore") as store:
            adapter = _oauth_store("sample")._serialization_adapter
            instant = datetime(2026, 12, 1, tzinfo=timezone.utc)
            entry = ManagedEntry(value={"encrypted": "synthetic"}, expires_at=instant)
            data = adapter.dump_dict(entry)
            self.assertEqual(data["expires_at"], instant.isoformat())
            self.assertEqual(data["delete_at"], instant)
            self.assertEqual(adapter.load_dict(data).value, entry.value)
            data.pop("delete_at")
            self.assertEqual(adapter.load_dict(data).expires_at, instant)
            self.assertNotIn("delete_at", adapter.dump_dict(ManagedEntry(value={"active": True})))
            store.assert_called_once()

    def test_oauth_and_job_claims_use_the_owned_database(self):
        from scribeflow.cloud_gateway import _oauth_store
        from scribeflow.cloud_dedup import FirestoreJobClaims, DATABASE
        with patch("scribeflow.cloud_oauth.RevocableFirestoreStore") as store:
            _oauth_store("sample")
            self.assertEqual(store.call_args.kwargs["database"], DATABASE)
        claims = FirestoreJobClaims("sample", None)
        self.assertIn("/databases/" + DATABASE + "/documents/", claims.collection_url)

    def test_oauth_store_isolated_by_client_and_origin_across_instances(self):
        from key_value.aio.stores.memory import MemoryStore
        from scribeflow.cloud_gateway import _isolate_oauth_store

        async def check():
            storage = MemoryStore()
            origin = "https://example.test"
            a = _isolate_oauth_store(storage, "client-a", origin)
            b = _isolate_oauth_store(storage, "client-b", origin)
            other_host = _isolate_oauth_store(storage, "client-a", "https://other.test")
            await storage.put("grant", {"token": "legacy"}, collection="mcp-upstream-tokens")
            self.assertIsNone(await a.get("grant", collection="mcp-upstream-tokens"))
            await a.put("grant", {"token": "synthetic-a"}, collection="mcp-upstream-tokens", ttl=60)
            self.assertIsNone(await b.get("grant", collection="mcp-upstream-tokens"))
            self.assertIsNone(await other_host.get("grant", collection="mcp-upstream-tokens"))
            restarted = _isolate_oauth_store(storage, "client-a", origin)
            self.assertEqual(await restarted.get("grant", collection="mcp-upstream-tokens"), {"token": "synthetic-a"})
            self.assertEqual(await storage.get("grant", collection="mcp-upstream-tokens"), {"token": "legacy"})
        asyncio.run(check())

    def test_google_form_is_forwarded_to_real_host_elicitation_and_fails_closed(self):
        from unittest.mock import AsyncMock
        from scribeflow.cloud_gateway import _host_approval_handler

        schema = {"requestedSchema": {"properties": {"approval_choice": {
            "enum": ["ALLOW_ONCE", "DENY_ONCE"], "enumNames": ["Allow once", "Do not allow"],
            "title": "Google permission",
        }}}}
        params = SimpleNamespace(model_dump=lambda **kwargs: schema)

        async def check():
            ctx = SimpleNamespace(elicit=AsyncMock(return_value=SimpleNamespace(action="accept", data="ALLOW_ONCE")))
            handler = _host_approval_handler(ctx, asyncio.get_running_loop())
            async def call():
                return await handler("Google action preview", None, params, None)
            result = await asyncio.to_thread(lambda: asyncio.run(call()))
            self.assertEqual(result.content, {"approval_choice": "ALLOW_ONCE"})
            ctx.elicit.assert_awaited_once_with("Google action preview", {
                "ALLOW_ONCE": {"title": "Allow once"}, "DENY_ONCE": {"title": "Do not allow"},
            }, response_title="Google permission")
            ctx.elicit.side_effect = RuntimeError("host does not support elicitation")
            denied = await asyncio.to_thread(lambda: asyncio.run(call()))
            self.assertEqual(denied.action, "decline")

        asyncio.run(check())

    def test_google_config_required(self):
        for key in ("SCRIBEFLOW_MCP_URL", "SCRIBEFLOW_GOOGLE_EMAIL",
                    "SCRIBEFLOW_GOOGLE_CLIENT_ID", "SCRIBEFLOW_GOOGLE_CLIENT_SECRET",
                    "SCRIBEFLOW_OAUTH_SEED", "SCRIBEFLOW_DRIVE_JOB_KEY"):
            with self.subTest(missing=key):
                settings = {**self.settings}
                settings.pop(key)
                with patch.dict(os.environ, settings, clear=True):
                    with self.assertRaises((KeyError, ValueError)):
                        create_server()

    def test_automatic_upgrade_and_explicit_replacement_are_marked_destructive(self):
        server = self.server()
        tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
        self.assertEqual(set(tools), {"get_profile", "get_google_profile_photo", "search_drive_files",
                                    "list_google_shared_drives", "check_drive_file", "transcribe_audio",
                                    "retranscribe_audio", "get_transcription_status", "publish_transcription",
                                    "list_transcriptions", "get_transcription_history", "get_transcription_capabilities",
                                    "trash_transcriptions"})
        self.assertTrue(tools["list_transcriptions"].annotations.read_only_hint)
        self.assertTrue(tools["get_transcription_history"].annotations.read_only_hint)
        self.assertEqual(tools["get_profile"].meta["openai/profile"], True)
        self.assertTrue(tools["transcribe_audio"].annotations.destructive_hint)
        self.assertTrue(tools["retranscribe_audio"].annotations.destructive_hint)
        self.assertTrue(tools["publish_transcription"].annotations.destructive_hint)
        self.assertTrue(tools["trash_transcriptions"].annotations.destructive_hint)
        self.assertEqual(set(tools["publish_transcription"].parameters["properties"]), {"operation"})
        self.assertIn("transcript_file_id", tools["retranscribe_audio"].parameters["properties"])

    def test_transcribe_tool_exposes_optional_context_fields(self):
        tools = {
            tool.name: tool for tool in asyncio.run(self.server().list_tools())
        }
        schema = tools["transcribe_audio"].parameters
        self.assertIn("file_id", schema["properties"])
        self.assertIn("keywords", schema["properties"])
        self.assertIn("prompt", schema["properties"])
        self.assertIn("retry", schema["properties"])
        self.assertIn("language", schema["properties"])
        for name in ("transcribe_audio", "retranscribe_audio"):
            tool = tools[name]
            output_format = tool.parameters["properties"]["output_format"]
            self.assertEqual(output_format["enum"], ["txt", "md"])
            self.assertEqual(output_format["default"], "txt")
            self.assertNotIn("output_format", tool.parameters.get("required", []))
            self.assertIn("'txt'", tool.description)
            self.assertIn("'md'", tool.description)
            self.assertEqual(tool.parameters["properties"]["model"]["type"], "string")
            self.assertNotIn("enum", tool.parameters["properties"]["model"])
            detail = tool.parameters["properties"]["detail"]
            self.assertEqual(detail["default"], "plain")
            self.assertEqual(detail["enum"], ["plain", "speakers", "words", "speakers_and_words"])
            self.assertNotIn("detail", tool.parameters.get("required", []))
            for key in ("keywords", "prompt", "language", "model", "detail", "output_format"):
                self.assertTrue(tool.parameters["properties"][key]["description"])
            self.assertIn("file name, folder path, metadata or conversation", tool.description)
            self.assertIn("Do not retry a refused call before the user answers", tool.description)
        self.assertIn("file_id", schema.get("required", []))
        self.assertNotIn("keywords", schema.get("required", []))
        self.assertNotIn("prompt", schema.get("required", []))
        self.assertNotIn("retry", schema.get("required", []))
        self.assertNotIn("language", schema.get("required", []))

    def test_capabilities_and_default_are_configured_at_gateway_start(self):
        from fastmcp import Client
        from fastmcp.server.auth import AccessToken
        server = self.server(SCRIBEFLOW_TRANSCRIPTION_MODEL="gemini-3.5-transcribe")
        grant = AccessToken(token="synthetic", client_id="owner", scopes=[], expires_at=int(time.time()) + 3600,
                            claims={"sub": "owner", "email": "owner@example.com", "email_verified": True})

        async def check():
            async with Client(server) as client:
                with patch("fastmcp.server.dependencies.get_access_token", return_value=grant):
                    result = (await client.call_tool("get_transcription_capabilities", {})).structured_content
                    self.assertEqual(result["default_model"], "gemini-3.5-transcribe")
                    self.assertFalse(result["reuse_only_default"])
                    self.assertEqual(result["default_output_format"], "txt")
                    self.assertEqual(len(result["models"]), 2)
                    self.assertIn("speakers", result["models"][1]["details"])
                    self.assertFalse(result["models"][1]["context_prompt"])
        asyncio.run(check())

    def test_owner_verified_google_email_required(self):
        owner = "owner@example.com"
        claims = {"email": owner, "email_verified": True, "sub": "google-123"}
        with patch("fastmcp.server.dependencies.get_access_token",
                   return_value=SimpleNamespace(claims=claims)):
            _require_owner(owner)
        for other in (
            None,
            {**claims, "email": "other@example.com"},
            {**claims, "email_verified": False},
            {**claims, "sub": None},
        ):
            with self.subTest(claims=other):
                with patch("fastmcp.server.dependencies.get_access_token",
                           return_value=SimpleNamespace(claims=other) if other else None):
                    with self.assertRaises(PermissionError):
                        _require_owner(owner)

    def test_linked_profile_uses_current_account_without_a_nickname(self):
        from fastmcp import Client
        from fastmcp.server.auth import AccessToken

        server = self.server(
            SCRIBEFLOW_GOOGLE_ADDITIONAL_EMAILS="second@example.com",
        )

        async def check():
            async with Client(server) as client:
                for email, subject in (("owner@example.com", "google-1"), ("second@example.com", "google-2")):
                    claims = {
                        "email": email, "sub": subject, "email_verified": True, "name": "Google user",
                        "picture": "https://example.com/profile.jpg",
                    }
                    with patch("fastmcp.server.dependencies.get_access_token",
                               return_value=AccessToken(token="fake", client_id=subject, scopes=[], claims=claims)):
                        profile = await client.call_tool("get_profile", {})
                        photo = await client.call_tool("get_google_profile_photo", {})
                    self.assertEqual(profile.structured_content, {
                        "id": subject, "email": email, "name": "Google user",
                    })
                    self.assertEqual(json.loads(profile.content[0].text), profile.structured_content)
                    self.assertEqual(photo.structured_content, {"picture": claims["picture"]})

        asyncio.run(check())

    def test_history_uses_only_the_selected_accounts_drive_grant(self):
        from fastmcp import Client
        from fastmcp.server.auth import AccessToken
        from scribeflow.linked_drive import DRIVE_SCOPE

        server = self.server(SCRIBEFLOW_GOOGLE_ADDITIONAL_EMAILS="second@example.com")
        async def check():
            async with Client(server) as client:
                for index, email in enumerate(("owner@example.com", "second@example.com")):
                    grant = AccessToken(token=f"test-{index}", client_id=f"client-{index}", scopes=[DRIVE_SCOPE],
                                        claims={"sub": f"google-{index}", "email": email, "email_verified": True})
                    with patch("fastmcp.server.dependencies.get_access_token", return_value=grant), \
                         patch("scribeflow.cloud_gateway.DriveMCP") as drive, \
                         patch("scribeflow.cloud_gateway.list_drive_transcriptions", return_value={"transcriptions": []}):
                        result = await client.call_tool("list_transcriptions", {"scope": "owned"})
                        self.assertEqual(result.structured_content["connected_google_account"], email)
                        self.assertEqual(drive.call_args.args[0].access_token, grant.token)
        asyncio.run(check())

    def test_transcribe_uses_the_selected_accounts_drive_grant(self):
        from cryptography.fernet import Fernet
        from fastmcp import Client
        from fastmcp.server.auth import AccessToken

        from scribeflow.linked_drive import DRIVE_SCOPE, DriveCredential

        key = Fernet.generate_key().decode()
        server = self.server(
            SCRIBEFLOW_DRIVE_JOB_KEY=key,
            SCRIBEFLOW_GOOGLE_ADDITIONAL_EMAILS="second@example.com third@example.com",
        )
        file_id = "audio_" + "a" * 26
        submitted = {"status": "submitted", "operation": "existing-test-operation"}

        async def check():
            async with Client(server) as client:
                for index, email in enumerate(("owner@example.com", "second@example.com", "third@example.com")):
                    subject = f"google-{index}"
                    binding = "sf-oauth-v2-" + "a" * 64 + "__" + str(index) * 43
                    grant = AccessToken(
                        token=f"account-token-{index}", client_id=subject, scopes=[DRIVE_SCOPE],
                        expires_at=int(time.time()) + 3600,
                        claims={"sub": subject, "email": email, "email_verified": True,
                                "scribeflow_connection_grant": binding},
                    )
                    with self.subTest(email=email), patch.dict(os.environ, {"SCRIBEFLOW_DRIVE_JOB_KEY": key}), \
                         patch("fastmcp.server.dependencies.get_access_token", return_value=grant), \
                         patch("scribeflow.cloud_gateway.check_file", return_value={
                             "name": "audio.wav", "can_download": True, "can_save_transcript": True, "size_bytes": 100,
                         }) as check_file, \
                         patch("scribeflow.cloud_gateway.DeduplicatingCloudRunJobs.start",
                               return_value=submitted) as launch:
                        result = await client.call_tool("transcribe_audio", {"file_id": file_id, "reuse_only": True})
                        self.assertEqual({**submitted, "note": result.structured_content["note"]}, result.structured_content)
                        self.assertIn("not a failure", result.structured_content["note"])
                        for state, explained in (("running", True), ("completed", False), ("failed", False)):
                            with patch("scribeflow.cloud_gateway.DeduplicatingCloudRunJobs.status",
                                       return_value={"status": state}):
                                polled = await client.call_tool("get_transcription_status", {"operation": "op"})
                            self.assertEqual("note" in polled.structured_content, explained)
                        check_file.assert_called_once()
                        self.assertEqual(check_file.call_args.args[0].access_token, grant.token)
                        self.assertEqual(check_file.call_args.kwargs, {})
                        launch.assert_called_once()
                        self.assertEqual(launch.call_args.kwargs["owner"], subject)
                        self.assertTrue(launch.call_args.kwargs["reuse_only"])
                        self.assertEqual(launch.call_args.kwargs["model"], "gpt-transcribe")
                        envelope = launch.call_args.kwargs["drive_envelope"]
                        opened = DriveCredential.open(envelope, file_id)
                        self.assertEqual(opened.access_token, grant.token)
                        self.assertEqual(opened.connection_grant, binding)
                        self.assertEqual(opened.owner, subject)

        asyncio.run(check())

    def test_oversized_video_is_refused_with_local_guidance_before_any_job(self):
        from cryptography.fernet import Fernet
        from fastmcp import Client
        from fastmcp.exceptions import ToolError
        from fastmcp.server.auth import AccessToken
        from scribeflow.cloud_storage import MAX_SOURCE_BYTES

        key = Fernet.generate_key().decode()
        server = self.server(SCRIBEFLOW_DRIVE_JOB_KEY=key)
        grant = AccessToken(
            token="fake", client_id="owner-id", scopes=["https://www.googleapis.com/auth/drive"],
            expires_at=int(time.time()) + 3600,
            claims={"sub": "owner-id", "email": "owner@example.com", "email_verified": True,
                    "scribeflow_connection_grant": "sf-oauth-v2-" + "b" * 64 + "__" + "x" * 43},
        )
        file = {"name": "meeting.MOV", "can_download": True, "size_bytes": MAX_SOURCE_BYTES}

        async def check():
            async with Client(server) as client:
                with patch.dict(os.environ, {"SCRIBEFLOW_DRIVE_JOB_KEY": key}), \
                     patch("fastmcp.server.dependencies.get_access_token", return_value=grant), \
                     patch("scribeflow.cloud_gateway.check_file", return_value=file), \
                     patch("scribeflow.cloud_gateway.DeduplicatingCloudRunJobs.start",
                           return_value={"status": "submitted"}) as submit:
                    await client.call_tool("transcribe_audio", {"file_id": "video_" + "a" * 25})
                    submit.assert_called_once()
                    file["size_bytes"] += 1
                    with self.assertRaisesRegex(ToolError, "scribeflow transcribe"):
                        await client.call_tool("transcribe_audio", {"file_id": "video_" + "a" * 25})
                    submit.assert_called_once()
        asyncio.run(check())

    def test_linked_replacement_keeps_explicit_transcript_id_and_markdown_format(self):
        from cryptography.fernet import Fernet
        from fastmcp import Client
        from fastmcp.server.auth import AccessToken

        key = Fernet.generate_key().decode()
        server = self.server(SCRIBEFLOW_DRIVE_JOB_KEY=key)
        audio_id = "audio_" + "a" * 25
        text_id = "transcript_" + "b" * 25

        async def check():
            async with Client(server) as client:
                grant = AccessToken(
                    token="fake", client_id="owner-id",
                    scopes=["https://www.googleapis.com/auth/drive"],
                    expires_at=int(time.time()) + 3600,
                    claims={"sub": "owner-id", "email": "owner@example.com", "email_verified": True,
                            "scribeflow_connection_grant": "sf-oauth-v2-" + "b" * 64 + "__" + "x" * 43},
                )
                with patch.dict(os.environ, {"SCRIBEFLOW_DRIVE_JOB_KEY": key}), \
                     patch("fastmcp.server.dependencies.get_access_token", return_value=grant), \
                     patch("scribeflow.cloud_gateway.check_file", return_value={
                         "name": "audio.m4a", "can_download": True,
                         "can_save_transcript": False, "size_bytes": 100,
                     }), \
                     patch("scribeflow.cloud_gateway.DeduplicatingCloudRunJobs.start",
                           return_value={"status": "submitted"}) as submit:
                    await client.call_tool("retranscribe_audio", {
                        "file_id": audio_id, "transcript_file_id": text_id,
                        "output_format": "md",
                    })
                    self.assertEqual(submit.call_args.kwargs["transcript_file_id"], text_id)
                    self.assertEqual(submit.call_args.kwargs["output_format"], "md")
        asyncio.run(check())

    def test_oauth_metadata_and_unauthorized_mcp(self):
        import httpx2 as httpx
        server = self.server()
        app = server.http_app(stateless_http=True)

        async def check():
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="https://scribeflow-mcp-123.asia-northeast3.run.app",
                ) as client:
                    metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
                    self.assertEqual(metadata.status_code, 200)
                    from scribeflow.cloud_gateway import _GOOGLE_EMAIL, _GOOGLE_PROFILE
                    from scribeflow.linked_drive import DRIVE_SCOPE
                    from mcp.shared.auth import OAuthClientInformationFull
                    expected_scopes = {"openid", _GOOGLE_EMAIL, _GOOGLE_PROFILE, DRIVE_SCOPE}
                    self.assertEqual(set(metadata.json()["scopes_supported"]), expected_scopes)
                    authorization = await client.get("/.well-known/oauth-authorization-server")
                    self.assertEqual(authorization.status_code, 200)
                    self.assertEqual(set(authorization.json()["scopes_supported"]), expected_scopes)
                    anonymous = await client.post("/mcp", json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/list",
                    }, headers={"Accept": "application/json, text/event-stream"})
                    self.assertEqual(anonymous.status_code, 401)
                    registration = await client.post("/register", json={
                        "client_name": "ChatGPT",
                        "redirect_uris": ["https://chatgpt.com/connector/oauth/callback"],
                        "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"],
                        "token_endpoint_auth_method": "none",
                    })
                    self.assertEqual(registration.status_code, 201)
                    self.assertTrue(registration.json().get("client_id"))
                    registered = OAuthClientInformationFull.model_validate(registration.json())
                    self.assertEqual(set(registered.validate_scope(" ".join(sorted(expected_scopes)))), expected_scopes)
                    # No hidden extra scope may be appended to the Google request.
                    self.assertNotIn("scope", server.auth._extra_authorize_params)
                    from urllib.parse import parse_qs, urlsplit
                    upstream = server.auth._build_upstream_authorize_url(
                        "synthetic-transaction", {"scopes": sorted(expected_scopes)}
                    )
                    self.assertEqual(set(parse_qs(urlsplit(upstream).query)["scope"][0].split()), expected_scopes)

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
