# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Thin async wrapper around the production Council MCP surface.

This module owns the MCP client session lifecycle. It does not mock,
cache, or reinterpret council responses — it forwards the arguments to
the published MCP tools and returns whatever the council says.

Tools used (all from `nomos/nat/plugin.py`):
  - council_authorize         → full pipeline, returns a writ if approved
  - council_check_writ_status → lifecycle state of an issued writ
  - council_get_public_key    → for the banner, proves live connection
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from nomos_runtime import ClientTLSConfig, require_secure_url, strict_transport_profile

logger = logging.getLogger(__name__)

_default_streamablehttp_client = streamablehttp_client
_default_client_session = ClientSession
_MCP_PROTOCOL_VERSION = "2025-03-26"
_DEFAULT_MCP_TIMEOUT = httpx.Timeout(30.0, read=300.0)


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


class CouncilClient:
    """Call the live council over its Streamable HTTP MCP endpoint.

    Per-call agent identity — the server decides which seeded agent (and
    therefore which auth token) to submit under, so the client doesn't
    bake an identity into its constructor.
    """

    # Sent on every MCP request so the monitor proxy can attribute demo
    # traffic in its dashboard. Ignored by the council itself.
    _SOURCE_HEADERS: ClassVar[dict[str, str]] = {"X-Council-Source": "demo"}

    def __init__(self, council_url: str, proxy_token: str = ""):
        self.council_url = council_url
        self.tls = ClientTLSConfig.from_env("NOMOS_COUNCIL")
        require_secure_url(
            council_url,
            tls=self.tls,
            label="NOMOS_COUNCIL_URL",
            strict=strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE")),
        )
        self.headers = dict(self._SOURCE_HEADERS)
        if proxy_token:
            self.headers["Authorization"] = f"Bearer {proxy_token}"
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
            factory = self.tls.mcp_http_client_factory()
            client: httpx.AsyncClient = factory(
                headers=headers if headers is not None else self.headers,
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

    async def __aenter__(self) -> CouncilClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    @asynccontextmanager
    async def session(self):
        """Yield an initialized MCP ClientSession against the council."""
        async with streamablehttp_client(
            self.council_url,
            headers=self.headers,
            httpx_client_factory=self._httpx_client_factory,
        ) as (
            read,
            write,
            _,
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session

    async def authorize(
        self, agent_id: str, auth_token: str, intent: dict[str, Any]
    ) -> dict[str, Any]:
        """Submit an intent to `council_authorize` and return the parsed result."""
        args = {
            "auth_token": auth_token,
            "agent_id": agent_id,
            **intent,
        }
        result = await self._call_tool("council_authorize", args)
        return _parse_tool_text(result)

    async def check_writ_status(
        self, agent_id: str, auth_token: str, writ_id: str
    ) -> dict[str, Any]:
        """Call `council_check_writ_status` and return the parsed result."""
        args = {
            "auth_token": auth_token,
            "writ_id": writ_id,
        }
        result = await self._call_tool("council_check_writ_status", args)
        return _parse_tool_text(result)

    async def get_public_key(self) -> dict[str, Any]:
        """Call `council_get_public_key` — used to confirm the link is live."""
        result = await self._call_tool("council_get_public_key", {})
        return _parse_tool_text(result)

    async def _call_tool_http(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        http_client = self._get_or_create_http_client()
        base_headers = {
            **self.headers,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": _MCP_PROTOCOL_VERSION,
        }
        init_resp = await http_client.post(
            self.council_url,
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
                self.council_url,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=session_headers,
            )
            await notif_resp.aread()
            notif_resp.raise_for_status()

            call_resp = await http_client.post(
                self.council_url,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                },
                headers=session_headers,
            )
            await call_resp.aread()
            call_resp.raise_for_status()
        finally:
            if session_id:
                delete_headers = {
                    **self.headers,
                    "MCP-Protocol-Version": negotiated_version,
                    "Mcp-Session-Id": session_id,
                }
                try:
                    del_resp = await http_client.delete(self.council_url, headers=delete_headers)
                    await del_resp.aread()
                except httpx.HTTPError:
                    logger.debug("MCP session DELETE ignored error", exc_info=True)

        rpc_result = _extract_rpc_result(
            call_resp.content,
            call_resp.headers.get("content-type", ""),
            request_id=2,
        )
        content_items = [
            SimpleNamespace(text=item["text"])
            for item in (rpc_result.get("content") or ())
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
        return SimpleNamespace(
            content=content_items,
            isError=bool(rpc_result.get("isError", False)),
            structuredContent=rpc_result.get("structuredContent"),
        )

    async def _call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        try:
            if (
                streamablehttp_client is _default_streamablehttp_client
                and ClientSession is _default_client_session
            ):
                return await self._call_tool_http(tool_name, arguments)
            async with self.session() as session:
                return await session.call_tool(tool_name, arguments=arguments)
        except Exception as exc:
            detail = _summarize_exception(exc)
            logger.exception("MCP tool call failed: %s: %s", tool_name, detail)
            raise RuntimeError(f"MCP {tool_name} failed: {detail}") from exc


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


def _parse_tool_text(result: Any) -> dict[str, Any]:
    """MCP tool results wrap a JSON-string payload in content[0].text."""
    try:
        text = result.content[0].text  # type: ignore[attr-defined]
    except (AttributeError, IndexError) as exc:
        raise RuntimeError(f"Unexpected MCP tool result shape: {result!r}") from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Tool returned non-JSON payload: {text!r}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"Tool returned non-object JSON payload: {text!r}")
    return payload


def _summarize_exception(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        leaves = _exception_group_leaves(exc)
        shown = " | ".join(f"{type(leaf).__name__}: {leaf}" for leaf in leaves[:4])
        extra = "" if len(leaves) <= 4 else f" | ... {len(leaves) - 4} more"
        return f"{exc.message} ({len(leaves)} sub-exception(s)): {shown}{extra}"
    return f"{type(exc).__name__}: {exc}"


def _exception_group_leaves(exc: BaseExceptionGroup) -> list[BaseException]:
    leaves: list[BaseException] = []
    for child in exc.exceptions:
        if isinstance(child, BaseExceptionGroup):
            leaves.extend(_exception_group_leaves(child))
        else:
            leaves.append(child)
    return leaves
