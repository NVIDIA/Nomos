# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCP client used by the gRPC council proxy."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from nomos_runtime import ClientTLSConfig
from nomos_runtime.mcp_http import (
    DEFAULT_MCP_HTTP_TIMEOUT,
    call_mcp_tool_http,
    rpc_result_to_namespace,
)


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

    def _get_or_create_http_client(self) -> httpx.AsyncClient:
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
                headers=self._headers,
                timeout=DEFAULT_MCP_HTTP_TIMEOUT,
                auth=None,
            )
            self._http_client = client
            self._http_client_loop = loop
        return self._http_client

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

    async def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> MCPToolResult:
        """Call an MCP tool over the pooled HTTP/1.1 keep-alive JSON-RPC client."""
        http_client = self._get_or_create_http_client()
        try:
            rpc_result = await call_mcp_tool_http(
                http_client,
                self._mcp_url,
                tool_name,
                arguments,
                headers=self._headers,
            )
        except (httpx.HTTPError, ValueError) as exc:
            raise MCPResponseError(f"MCP tool {tool_name!r} failed: {exc}") from exc
        return parse_mcp_tool_result(rpc_result_to_namespace(rpc_result))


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
