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
from typing import Any, ClassVar

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from nomos_runtime import ClientTLSConfig, require_secure_url, strict_transport_profile

logger = logging.getLogger(__name__)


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
            client: httpx.AsyncClient = factory(headers=headers, timeout=timeout, auth=auth)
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

    async def _call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        try:
            async with self.session() as session:
                return await session.call_tool(tool_name, arguments=arguments)
        except Exception as exc:
            detail = _summarize_exception(exc)
            logger.exception("MCP tool call failed: %s: %s", tool_name, detail)
            raise RuntimeError(f"MCP {tool_name} failed: {detail}") from exc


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
