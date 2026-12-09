# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCP client used by the gRPC council proxy."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Protocol

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from nomos_runtime import ClientTLSConfig

logger = logging.getLogger(__name__)

_default_streamablehttp_client = streamablehttp_client
_default_client_session = ClientSession
_MCP_PROTOCOL_VERSION = "2025-03-26"
_DEFAULT_MCP_TIMEOUT = httpx.Timeout(30.0, read=300.0)


@dataclass(frozen=True)
class MCPToolResult:
    """Parsed MCP tool response plus the exact JSON text returned by MCP."""

    data: dict[str, Any]
    raw_json: str


class MCPToolClient(Protocol):
    """Minimal client interface needed by the gRPC proxy."""

    async def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> MCPToolResult:
        """Call an MCP tool and return its JSON object result."""


class MCPResponseError(RuntimeError):
    """Raised when the MCP service returns a response the proxy cannot expose."""


class _BorrowedAsyncClient:
    """Non-closing proxy so streamablehttp_client reuses one pooled AsyncClient."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def __aenter__(self) -> _BorrowedAsyncClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


class StreamableHttpMCPClient:
    """Thin MCP Streamable HTTP client for council tool calls.

    `headers` are sent on every request and used by the council monitor's
    proxy to attribute traffic origin (`X-Council-Source`). Pass `None`
    (the default) for direct callers; the gRPC proxy passes
    `{"X-Council-Source": "grpc"}`.
    """

    def __init__(
        self,
        mcp_url: str,
        *,
        headers: Mapping[str, str] | None = None,
        tls: ClientTLSConfig | None = None,
    ):
        self._mcp_url = mcp_url
        self._headers: dict[str, str] | None = dict(headers) if headers else None
        self._tls = tls or ClientTLSConfig()
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop: asyncio.AbstractEventLoop | None = None

    def _get_or_create_http_client(
        self,
        *,
        headers: Any = None,
        timeout: Any = None,
        auth: Any = None,
    ) -> httpx.AsyncClient:
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if (
            self._http_client is None
            or self._http_client.is_closed
            or self._http_client_loop is not loop
        ):
            factory = self._tls.mcp_http_client_factory()
            client: httpx.AsyncClient = factory(
                headers=headers if headers is not None else self._headers,
                timeout=timeout if timeout is not None else _DEFAULT_MCP_TIMEOUT,
                auth=auth,
            )
            self._http_client = client
            self._http_client_loop = loop
        return self._http_client

    def _httpx_client_factory(
        self,
        headers: Any = None,
        timeout: Any = None,
        auth: Any = None,
    ) -> _BorrowedAsyncClient:
        return _BorrowedAsyncClient(
            self._get_or_create_http_client(headers=headers, timeout=timeout, auth=auth)
        )

    async def aclose(self) -> None:
        """Close the pooled HTTP client, if one was created."""
        client = self._http_client
        self._http_client = None
        self._http_client_loop = None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def __aenter__(self) -> StreamableHttpMCPClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    @asynccontextmanager
    async def _session(self):
        async with streamablehttp_client(
            self._mcp_url,
            headers=self._headers,
            httpx_client_factory=self._httpx_client_factory,
        ) as (
            read,
            write,
            _,
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session

    async def _call_tool_http(self, tool_name: str, arguments: Mapping[str, Any]) -> MCPToolResult:
        """Execute a stateless/session-aware MCP call over the pooled keep-alive client."""
        http_client = self._get_or_create_http_client()
        base_headers = {
            **(self._headers or {}),
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": _MCP_PROTOCOL_VERSION,
        }
        try:
            init_resp = await http_client.post(
                self._mcp_url,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": _MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "nomos-client", "version": "1.0"},
                    },
                },
                headers=base_headers,
            )
            await init_resp.aread()
            init_resp.raise_for_status()
            init_result = _extract_rpc_result(
                init_resp.content,
                init_resp.headers.get("content-type", ""),
                request_id=1,
            )
            negotiated_version = str(init_result.get("protocolVersion") or _MCP_PROTOCOL_VERSION)
            session_id = init_resp.headers.get("mcp-session-id", "").strip()

            session_headers = {
                **base_headers,
                "MCP-Protocol-Version": negotiated_version,
            }
            if session_id:
                session_headers["Mcp-Session-Id"] = session_id

            try:
                notif_resp = await http_client.post(
                    self._mcp_url,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=session_headers,
                )
                await notif_resp.aread()
                notif_resp.raise_for_status()

                call_resp = await http_client.post(
                    self._mcp_url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": dict(arguments)},
                    },
                    headers=session_headers,
                )
                await call_resp.aread()
                call_resp.raise_for_status()
            finally:
                if session_id:
                    delete_headers = {
                        **(self._headers or {}),
                        "MCP-Protocol-Version": negotiated_version,
                        "Mcp-Session-Id": session_id,
                    }
                    try:
                        del_resp = await http_client.delete(self._mcp_url, headers=delete_headers)
                        await del_resp.aread()
                    except httpx.HTTPError:
                        logger.debug("MCP session DELETE ignored error", exc_info=True)

            rpc_result = _extract_rpc_result(
                call_resp.content,
                call_resp.headers.get("content-type", ""),
                request_id=2,
            )
        except (httpx.HTTPError, ValueError) as exc:
            raise MCPResponseError(f"MCP tool {tool_name!r} failed: {exc}") from exc

        content_items = [
            SimpleNamespace(text=item["text"])
            for item in (rpc_result.get("content") or ())
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
        result_ns = SimpleNamespace(
            content=content_items,
            isError=bool(rpc_result.get("isError", False)),
            structuredContent=rpc_result.get("structuredContent"),
        )
        return parse_mcp_tool_result(result_ns)

    async def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> MCPToolResult:
        if (
            streamablehttp_client is _default_streamablehttp_client
            and ClientSession is _default_client_session
        ):
            return await self._call_tool_http(tool_name, arguments)
        async with self._session() as session:
            result = await session.call_tool(tool_name, arguments=dict(arguments))
        return parse_mcp_tool_result(result)


def _iter_sse_json_events(data: bytes) -> list[dict[str, Any]]:
    text = data.decode("utf-8", errors="replace")
    events: list[dict[str, Any]] = []
    data_lines: list[str] = []

    def flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines).strip()
        data_lines.clear()
        if not raw or raw == "[DONE]":
            return
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            events.append(parsed)

    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        if line == "":
            flush()
        elif line.startswith(":"):
            continue
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    flush()
    return events


def _extract_rpc_result(data: bytes, content_type: str, *, request_id: int) -> dict[str, Any]:
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type == "text/event-stream":
        messages = _iter_sse_json_events(data)
    else:
        parsed = json.loads(data)
        messages = [parsed] if isinstance(parsed, dict) else []

    for message in messages:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ValueError("invalid MCP response")
        if type(message.get("id")) is int and message["id"] == request_id:
            if "error" in message:
                raise ValueError(f"MCP JSON-RPC error: {message['error']}")
            rpc_result = message.get("result")
            if not isinstance(rpc_result, dict):
                raise ValueError("unsuccessful MCP response")
            return rpc_result
    raise ValueError("missing MCP response")


def parse_mcp_tool_result(result: Any) -> MCPToolResult:
    """Parse the JSON text body used by MCP council tools."""
    try:
        text = result.content[0].text  # type: ignore[attr-defined]
    except (AttributeError, IndexError) as exc:
        raise MCPResponseError(f"unexpected MCP tool result shape: {result!r}") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MCPResponseError("MCP tool returned non-JSON text") from exc
    if not isinstance(data, dict):
        raise MCPResponseError("MCP tool returned JSON that is not an object")
    return MCPToolResult(data=data, raw_json=text)
