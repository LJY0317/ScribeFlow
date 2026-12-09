"""Google Drive's official stateless MCP client (no Drive REST fallback).

The pinned FastMCP SDK already implements the 2026-07-28 protocol and
server-driven form elicitation. Keep auth, approval presentation and execution
location outside this data-access boundary.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path


DRIVE_MCP_URL = "https://drivemcp.googleapis.com/mcp/v1"
PROTOCOL_VERSION = "2026-07-28"
_MIB = 1024 * 1024
# The official endpoint rejected real audio >10 MB on 2026-12-07.
# Use a conservative decimal-byte bound until the exact boundary is verified.
MAX_DIRECT_MCP_BYTES = 10_000_000


class DriveMCPError(RuntimeError):
    """A failed or unverified MCP operation; never retry a write implicitly."""

    def __init__(self, message: str, *, reason: str = "drive_error"):
        super().__init__(message)
        self.reason = reason


class DriveApprovalRequired(DriveMCPError):
    """Google requested human approval, but this execution cannot collect it."""


def _argument_digest(arguments: dict) -> str:
    return hashlib.sha256(json.dumps(arguments, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(repr=False)
class ApprovalReply:
    tool: str
    argument_digest: str
    request_state: str
    response: object
    consumed: bool = False


class DriveApprovalChallenge(DriveApprovalRequired):
    """A genuine upstream MCP suspension; no tool action has executed yet."""

    def __init__(self, tool: str, args: dict, result):
        super().__init__("Google requires explicit user approval")
        self.tool = tool
        self.argument_digest = _argument_digest(args)
        self.result = result
        self.document_version = None


class DriveDownloadTooLarge(DriveMCPError):
    """The direct official MCP endpoint cannot return this blob."""


def quote_query(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _object_result(result, tool: str) -> dict:
    if result.is_error:
        raise DriveMCPError(f"Google Drive MCP {tool} failed", reason="provider_tool_error")
    data = result.structured_content
    if tool == "trash_file" and data is None and not result.content:
        return {}  # The official trash tool has an empty success response.
    # Standard MCP text-only structured-object compatibility, not a REST fallback.
    if data is None and len(result.content) == 1:
        text = getattr(result.content[0], "text", None)
        if isinstance(text, str):
            try:
                data = json.loads(text)
            except ValueError:
                pass
    if not isinstance(data, dict):
        raise DriveMCPError(f"Unexpected Google Drive MCP {tool} result", reason="invalid_response")
    return data


class DriveMCP:
    def __init__(self, credential, *, elicitation_handler=None, binary_transfer=None,
                 defer_approval=False, approval_reply=None, authorization_check=None):
        self.credential = credential
        self.elicitation_handler = elicitation_handler
        self.binary_transfer = binary_transfer
        self.defer_approval = defer_approval
        self.approval_reply = approval_reply
        self.authorization_check = authorization_check

    async def _call_async(self, tool: str, args: dict, *, response_limit: int) -> dict:
        from fastmcp import Client
        from fastmcp.client.elicitation import ElicitResult
        from fastmcp.client.transports import StreamableHttpTransport
        from mcp.shared.exceptions import MCPError
        from mcp.types import Implementation, InputRequiredResult
        from . import __version__

        approval_required = False

        async def elicit(message, response_type, params, context):
            nonlocal approval_required
            if self.elicitation_handler is None:
                approval_required = True
                return ElicitResult(action="decline")
            response = await self.elicitation_handler(message, response_type, params, context)
            if (response.action != "accept" or (response.content or {}).get("approval_choice") == "DENY_ONCE"):
                approval_required = True
            return response

        try:
            transport = StreamableHttpTransport(
                DRIVE_MCP_URL, auth=self.credential.access_token,
                max_sse_event_size=response_limit,
            )
            async with Client(
                transport, mode=PROTOCOL_VERSION, cache=False,
                client_info=Implementation(name="ScribeFlow", version=__version__),
                elicitation_handler=elicit,
            ) as client:
                if self.defer_approval:
                    # The SDK's high-level call automatically drives forms. For
                    # modern hosts we must preserve the actual upstream state
                    # across requests rather than answer a different challenge.
                    reply = self.approval_reply
                    options = {}
                    if reply is not None and not reply.consumed:
                        if reply.tool == tool and reply.argument_digest == _argument_digest(args):
                            options = {"request_state": reply.request_state,
                                       "input_responses": {"approval_choice": reply.response}}
                            reply.consumed = True  # never replay after a lost response
                        elif tool in {"create_file", "upload_file_revision", "trash_file"}:
                            raise DriveMCPError("The approved operation no longer matches the current write")
                    raw = await client.session.call_tool(name=tool, arguments=args,
                                                        allow_input_required=True, **options)
                    if isinstance(raw, InputRequiredResult):
                        raise DriveApprovalChallenge(tool, args, raw)
                    return _object_result(raw, tool)
                result = await client.call_tool(tool, args, raise_on_error=False)
                if approval_required:
                    raise DriveApprovalRequired("Google requires explicit user approval")
                return _object_result(result, tool)
        except DriveMCPError:
            raise
        except Exception as exc:
            if approval_required:
                raise DriveApprovalRequired("Google requires explicit user approval") from None
            # SDK/HTTP errors can contain private file data. Keep only the type.
            if isinstance(exc, MCPError) and exc.code == -32603:
                raise DriveMCPError(f"Google Drive MCP {tool}: internal RPC error (-32603)",
                                    reason="provider_internal_error") from None
            raise DriveMCPError(f"Google Drive MCP {tool}: {type(exc).__name__}",
                                reason="sdk_or_transport_error") from None

    def call(self, tool: str, args: dict, *, response_limit: int = _MIB) -> dict:
        if self.authorization_check is not None:
            self.authorization_check()
        return asyncio.run(self._call_async(tool, args, response_limit=response_limit))

    def metadata(self, file_id: str) -> dict:
        result = self.call("get_file_metadata", {"fileId": file_id, "excludeContentSnippets": True})
        if result.get("id") != file_id and file_id != "root":
            raise DriveMCPError("Unexpected metadata file ID")
        if not result.get("id"):
            raise DriveMCPError("Missing metadata file ID")
        return result

    def search_page(self, query: str, page_token: str = "", *, page_size: int = 100) -> dict:
        args = {"query": query, "pageSize": page_size, "excludeContentSnippets": True}
        if page_token:
            args["pageToken"] = page_token
        result = self.call("search_files", args)
        if not isinstance(result.get("files", []), list):
            raise DriveMCPError("Invalid Drive search response")
        return result

    def search(self, query: str) -> list[dict]:
        files = {}
        seen_tokens = set()
        token = ""
        while True:
            page = self.search_page(query, token)
            # Exact-name searches drive duplicate-cost and no-overwrite
            # decisions. An incomplete result cannot prove absence.
            if page.get("incompleteSearch"):
                raise DriveMCPError("Google Drive search is incomplete; no absence or uniqueness can be verified")
            for record in page.get("files", []):
                if not isinstance(record, dict) or not record.get("id"):
                    raise DriveMCPError("Missing Drive search result ID")
                files[record["id"]] = record
            token = page.get("nextPageToken", "")
            if not token:
                return list(files.values())
            if token in seen_tokens:
                raise DriveMCPError("Repeated Drive search page token")
            seen_tokens.add(token)

    def list_shared_drives(self, page_token: str = "") -> dict:
        args = {"pageSize": 100}
        if page_token:
            args["pageToken"] = page_token
        return self.call("list_shared_drives", args)

    def _download_content(self, record: dict) -> str:
        try:
            size = int(record["fileSize"])
            if size < 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise DriveMCPError("Blob file size is required for bounded download", reason="invalid_metadata") from None
        if size > MAX_DIRECT_MCP_BYTES:
            raise DriveDownloadTooLarge("Google Drive MCP direct download is limited to 10 MB; a validated official large-file transfer path is required", reason="download_size_limit")
        args = {"fileId": record["id"]}
        # An SSE event can contain both the structured object and its JSON-text
        # representation. Size this transport limit from the declared blob size.
        encoded_size = 4 * ((size + 2) // 3)
        result = self.call("download_file_content", args, response_limit=2 * encoded_size + _MIB)
        content = result.get("content")
        if result.get("id") != record["id"] or not isinstance(content, str):
            raise DriveMCPError("Unexpected downloaded file ID or content", reason="invalid_response")
        if len(content) != encoded_size:
            raise DriveMCPError("Downloaded file size does not match metadata", reason="download_integrity_error")
        return content

    def download_to(self, record: dict, destination: Path) -> str:
        if self.binary_transfer is not None:
            if self.authorization_check is not None:
                self.authorization_check()
            from .drive_transfer import DriveTransferError
            try:
                return self.binary_transfer.download(self, record, destination)
            except DriveTransferError as exc:
                raise DriveMCPError(str(exc)) from None
        content = self._download_content(record)
        digest = hashlib.sha256()
        size = 0
        # Do not allocate a second full-size binary buffer. Caller owns the
        # private temporary directory and its cleanup on all failures.
        with destination.open("wb") as output:
            for start in range(0, len(content), _MIB):
                chunk = base64.b64decode(content[start:start + _MIB], validate=True)
                output.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        if size != int(record["fileSize"]):
            raise DriveMCPError("Decoded file size does not match metadata")
        return digest.hexdigest()

    def read_blob(self, record: dict) -> bytes:
        content = self._download_content(record)
        try:
            data = base64.b64decode(content, validate=True)
        except ValueError:
            raise DriveMCPError("Invalid base64 in Drive download", reason="download_integrity_error") from None
        if len(data) != int(record["fileSize"]):
            raise DriveMCPError("Decoded file size does not match metadata", reason="download_integrity_error")
        return data

    def create_text(self, parent_id: str, name: str, data: bytes, mime_type: str) -> dict:
        result = self.call("create_file", {
            "title": name, "parentId": parent_id, "contentMimeType": mime_type,
            "textContent": data.decode("utf-8"), "disableConversionToGoogleType": True,
        })
        if (not result.get("id") or result.get("title") != name
                or result.get("parentId") != parent_id or result.get("mimeType") != mime_type):
            raise DriveMCPError("Unverified created file; do not retry automatically")
        return result

    def replace_text(self, record: dict, data: bytes, mime_type: str) -> dict:
        etag = record.get("etag")
        if not etag:
            raise DriveMCPError("An exact file ETag is required for replacement")
        revision = self.call("upload_file_revision", {
            "fileId": record["id"], "contentMimeType": mime_type,
            "textContent": data.decode("utf-8"), "etag": etag,
        })
        if not revision.get("id"):
            raise DriveMCPError("Unverified uploaded revision; do not retry automatically")
        # The revision ID is not a Drive file ID. Preserve the existing link.
        return {"id": record["id"], "revision_id": revision["id"], "etag": revision.get("fileEtag")}
