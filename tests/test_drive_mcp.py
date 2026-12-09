"""Google Drive MCP contract tests; no credentials, network or paid model calls."""

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from scribeflow.drive_mcp import (DriveMCP, DriveMCPError, DriveDownloadTooLarge,
                                 MAX_DIRECT_MCP_BYTES, PROTOCOL_VERSION, quote_query)


class DriveMCPTests(unittest.TestCase):
    def setUp(self):
        self.drive = DriveMCP(SimpleNamespace(access_token="test-token"))

    def test_revocation_blocks_new_mcp_calls_and_native_download(self):
        from unittest.mock import Mock
        from scribeflow.cloud_grant import ConnectionRevoked
        check = Mock(side_effect=ConnectionRevoked("revoked"))
        native = Mock()
        drive = DriveMCP(SimpleNamespace(access_token="test-token"), binary_transfer=native, authorization_check=check)
        with patch.object(drive, "_call_async") as call:
            with self.assertRaises(ConnectionRevoked):
                drive.metadata("test-file")
            call.assert_not_called()
        with self.assertRaises(ConnectionRevoked):
            drive.download_to({"id": "test-file"}, Path("unused"))
        native.download.assert_not_called()

    def test_uses_stateless_sdk_and_no_data_cache(self):
        with patch("fastmcp.Client") as client, patch(
            "fastmcp.client.transports.StreamableHttpTransport"
        ) as transport:
            connected = client.return_value.__aenter__.return_value
            connected.call_tool = AsyncMock(return_value=SimpleNamespace(
                is_error=False, structured_content={"id": "test-file"}, content=[],
            ))
            self.assertEqual(self.drive.metadata("test-file"), {"id": "test-file"})
            self.assertEqual(transport.call_args.kwargs["auth"], "test-token")
            self.assertEqual(client.call_args.kwargs["mode"], PROTOCOL_VERSION)
            self.assertFalse(client.call_args.kwargs["cache"])
            connected.call_tool.assert_awaited_once_with("get_file_metadata", {
                "fileId": "test-file", "excludeContentSnippets": True,
            }, raise_on_error=False)

    def test_sdk_replays_google_form_with_unchanged_request_binding(self):
        import httpx2
        from fastmcp.client.transports import StreamableHttpTransport
        from fastmcp.client.elicitation import ElicitResult

        calls = []
        approvals = []
        record = {"id": "test-file", "title": "recording.m4a"}

        async def handler(request):
            if request.method != "POST":
                return httpx2.Response(405)
            self.assertEqual(request.headers.get("authorization"), "Bearer test-token")
            self.assertEqual(request.headers.get("mcp-protocol-version"), PROTOCOL_VERSION)
            body = json.loads(request.content)
            if body["method"] == "tools/list":
                result = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private", "tools": [
                    {"name": "get_file_metadata", "inputSchema": {"type": "object"}},
                ]}
            elif body["method"] == "tools/call":
                params = body["params"]
                calls.append(params)
                if len(calls) == 1:
                    result = {"resultType": "input_required", "requestState": "opaque-binding",
                              "inputRequests": {"approval_choice": {"method": "elicitation/create",
                                  "params": {"mode": "form", "message": "Test Google approval",
                                      "requestedSchema": {"type": "object", "required": ["approval_choice"],
                                          "properties": {"approval_choice": {"type": "string", "enum": ["ALLOW_ONCE", "DENY_ONCE"],
                                              "enumNames": ["Allow once", "Don't allow"]}}}}}}}
                else:
                    result = {"resultType": "complete", "content": [], "structuredContent": record}
            else:
                self.fail(f"Unexpected MCP method: {body['method']}")
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

        def factory(**kwargs):
            return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), **kwargs)

        def transport(*args, **kwargs):
            return StreamableHttpTransport(*args, httpx_client_factory=factory, **kwargs)

        async def elicit(message, response_type, params, context):
            approvals.append(message)
            return ElicitResult(action="accept", content={"approval_choice": "ALLOW_ONCE"})

        drive = DriveMCP(SimpleNamespace(access_token="test-token"), elicitation_handler=elicit)
        with patch("fastmcp.client.transports.StreamableHttpTransport", side_effect=transport):
            self.assertEqual(drive.metadata("test-file"), record)
        self.assertEqual(approvals, ["Test Google approval"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["arguments"], calls[1]["arguments"])
        self.assertEqual(calls[1]["requestState"], "opaque-binding")
        self.assertEqual(calls[1]["inputResponses"]["approval_choice"]["content"], {"approval_choice": "ALLOW_ONCE"})

    def test_text_only_json_result_and_error_do_not_disclose_content(self):
        from scribeflow.drive_mcp import _object_result
        content = [SimpleNamespace(text=json.dumps({"id": "test-file"}))]
        self.assertEqual(_object_result(SimpleNamespace(
            is_error=False, structured_content=None, content=content,
        ), "get_file_metadata"), {"id": "test-file"})
        with self.assertRaisesRegex(DriveMCPError, "failed") as caught:
            _object_result(SimpleNamespace(is_error=True, content=content), "get_file_metadata")
        self.assertNotIn("test-file", str(caught.exception))
        self.assertEqual(caught.exception.reason, "provider_tool_error")
        empty = SimpleNamespace(is_error=False, structured_content=None, content=[])
        self.assertEqual(_object_result(empty, "trash_file"), {})
        with self.assertRaises(DriveMCPError):
            _object_result(empty, "create_file")

    def test_deferred_google_approval_preserves_real_binding_and_arguments(self):
        import httpx2
        from fastmcp.client.transports import StreamableHttpTransport
        from fastmcp.client.elicitation import ElicitResult
        from mcp.types import ElicitResult as WireElicitResult
        from scribeflow.drive_mcp import ApprovalReply, DriveApprovalChallenge

        calls = []
        record = {"id": "text-id", "title": "recording.txt", "parentId": "folder-id", "mimeType": "text/plain"}

        async def handler(request):
            self.assertEqual(request.method, "POST")
            body = json.loads(request.content)
            if body["method"] == "tools/call":
                params = body["params"]
                calls.append(params)
                self.assertIn("elicitation", params["_meta"]["io.modelcontextprotocol/clientCapabilities"])
                if "inputResponses" not in params:
                    result = {"resultType": "input_required", "requestState": "original-google-binding",
                              "inputRequests": {"approval_choice": {"method": "elicitation/create", "params": {
                                  "mode": "form", "message": "Approve this specific write", "requestedSchema": {
                                      "type": "object", "properties": {"approval_choice": {"type": "string", "enum": ["ALLOW_ONCE", "DENY_ONCE"], "enumNames": ["Allow once", "Don't allow"]}}}}}}}
                else:
                    self.assertEqual(params["requestState"], "original-google-binding")
                    self.assertEqual(params["arguments"], calls[0]["arguments"])
                    result = {"resultType": "complete", "content": [], "structuredContent": record}
            elif body["method"] == "tools/list":
                result = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private", "tools": [
                    {"name": "create_file", "inputSchema": {"type": "object"}},
                ]}
            else:
                self.fail(f"Unexpected MCP method: {body['method']}")
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

        def factory(**kwargs):
            return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), **kwargs)

        def transport(*args, **kwargs):
            return StreamableHttpTransport(*args, httpx_client_factory=factory, **kwargs)

        async def forbidden_callback(*args):
            self.fail("A deferred call must not auto-answer the form")
            return ElicitResult(action="decline")

        credential = SimpleNamespace(access_token="test-token")
        with patch("fastmcp.client.transports.StreamableHttpTransport", side_effect=transport):
            first = DriveMCP(credential, defer_approval=True, elicitation_handler=forbidden_callback)
            with self.assertRaises(DriveApprovalChallenge) as caught:
                first.create_text("folder-id", "recording.txt", b"speech", "text/plain")
            challenge = caught.exception
            self.assertEqual(len(calls), 1)
            reply = ApprovalReply(challenge.tool, challenge.argument_digest, challenge.result.request_state,
                                  WireElicitResult(action="accept", content={"approval_choice": "ALLOW_ONCE"}))
            next_drive = DriveMCP(credential, defer_approval=True, approval_reply=reply, elicitation_handler=forbidden_callback)
            with self.assertRaisesRegex(DriveMCPError, "no longer matches"):
                next_drive.create_text("folder-id", "changed.txt", b"speech", "text/plain")
            self.assertEqual(len(calls), 1)
            self.assertFalse(reply.consumed)
            self.assertEqual(next_drive.create_text("folder-id", "recording.txt", b"speech", "text/plain"), record)
            self.assertTrue(reply.consumed)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1]["inputResponses"]["approval_choice"]["content"], {"approval_choice": "ALLOW_ONCE"})

    def test_search_deduplicates_across_pages_and_uses_mcp_query(self):
        with patch.object(self.drive, "call", side_effect=[
            {"files": [{"id": "a"}], "nextPageToken": "page2"},
            {"files": [{"id": "a"}, {"id": "b"}]},
        ]) as call:
            query = "title = " + quote_query("Owner's file")
            self.assertEqual(self.drive.search(query), [{"id": "a"}, {"id": "b"}])
            self.assertEqual(query, "title = 'Owner\\'s file'")
            self.assertEqual(call.call_args_list[0].args[1], {
                "query": query, "pageSize": 100, "excludeContentSnippets": True,
            })
            self.assertEqual(call.call_args_list[1].args[1]["pageToken"], "page2")

    def test_incomplete_search_never_proves_absence_or_uniqueness(self):
        with patch.object(self.drive, "call", side_effect=[
            {"files": [{"id": "a"}], "nextPageToken": "page2"},
            {"files": [], "incompleteSearch": True},
        ]):
            with self.assertRaisesRegex(DriveMCPError, "incomplete"):
                self.drive.search("title = 'recording.txt'")

    def test_download_decodes_exact_bytes_and_hash_without_second_full_buffer(self):
        audio = bytes(range(256)) * 5000
        record = {"id": "audio", "fileSize": str(len(audio))}
        with tempfile.TemporaryDirectory() as directory, patch.object(
            self.drive, "call", return_value={"id": "audio", "content": base64.b64encode(audio).decode()},
        ) as call:
            output = Path(directory) / "audio.m4a"
            self.assertEqual(self.drive.download_to(record, output), hashlib.sha256(audio).hexdigest())
            self.assertEqual(output.read_bytes(), audio)
            self.assertGreater(call.call_args.kwargs["response_limit"], len(audio))
            self.assertEqual(call.call_args.args, ("download_file_content", {"fileId": "audio"}))

    def test_internal_rpc_error_is_classified_without_private_details(self):
        from mcp.shared.exceptions import MCPError
        with patch("fastmcp.Client") as client, patch("fastmcp.client.transports.StreamableHttpTransport"):
            connected = client.return_value.__aenter__.return_value
            connected.call_tool = AsyncMock(side_effect=MCPError(-32603, "private provider message", {"private": "body"}))
            with self.assertRaises(DriveMCPError) as caught:
                self.drive.read_blob({"id": "text", "fileSize": "1"})
            self.assertEqual(caught.exception.reason, "provider_internal_error")
            self.assertIn("-32603", str(caught.exception))
            self.assertNotIn("private", str(caught.exception))
            connected.call_tool.assert_awaited_once()

    def test_invalid_base64_is_classified_without_payload(self):
        with patch.object(self.drive, "call", return_value={"id": "text", "content": "?xx?"}) as call:
            with self.assertRaises(DriveMCPError) as caught:
                self.drive.read_blob({"id": "text", "fileSize": "1"})
            self.assertEqual(caught.exception.reason, "download_integrity_error")
            self.assertNotIn("?xx?", str(caught.exception))
            call.assert_called_once()

    def test_incomplete_or_wrong_download_is_not_accepted(self):
        with patch.object(self.drive, "call", return_value={"id": "other", "content": "YQ=="}):
            with self.assertRaises(DriveMCPError):
                self.drive.read_blob({"id": "audio", "fileSize": "1"})
        with patch.object(self.drive, "call", return_value={"id": "audio", "content": "YQ=="}):
            with self.assertRaises(DriveMCPError):
                self.drive.read_blob({"id": "audio", "fileSize": "2"})

    def test_oversize_blob_is_rejected_without_network_or_file_creation(self):
        record = {"id": "audio", "fileSize": str(MAX_DIRECT_MCP_BYTES + 1)}
        with tempfile.TemporaryDirectory() as directory, patch.object(self.drive, "call") as call:
            output = Path(directory) / "audio.m4a"
            with self.assertRaises(DriveDownloadTooLarge):
                self.drive.download_to(record, output)
            self.assertFalse(output.exists())
            call.assert_not_called()

    def test_create_plain_markdown_without_conversion(self):
        record = {"id": "text", "title": "sample.md", "parentId": "folder", "mimeType": "text/markdown"}
        with patch.object(self.drive, "call", return_value=record) as call:
            self.assertEqual(self.drive.create_text("folder", "sample.md", b"# speech", "text/markdown"), record)
            call.assert_called_once_with("create_file", {
                "title": "sample.md", "parentId": "folder", "contentMimeType": "text/markdown",
                "textContent": "# speech", "disableConversionToGoogleType": True,
            })

    def test_update_uses_exact_etag_and_preserves_file_id_not_revision_id(self):
        record = {"id": "text", "etag": "opaque-token"}
        with patch.object(self.drive, "call", return_value={"id": "revision-2", "fileEtag": "new"}) as call:
            self.assertEqual(self.drive.replace_text(record, b"speech", "text/plain"), {
                "id": "text", "revision_id": "revision-2", "etag": "new",
            })
            call.assert_called_once_with("upload_file_revision", {
                "fileId": "text", "contentMimeType": "text/plain", "textContent": "speech", "etag": "opaque-token",
            })
        with patch.object(self.drive, "call") as call, self.assertRaises(DriveMCPError):
            self.drive.replace_text({"id": "text"}, b"speech", "text/plain")
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
