# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authenticate MCP HTTP transport with the Council Service's agent accounts."""

from collections.abc import Awaitable, Callable

from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from nomos.service.council_service import request_agent_token
from nomos.service.errors import DEPENDENCY_TRANSPORT_ERRORS, DependencyUnavailableError

TokenVerifier = Callable[[str], Awaitable[bool]]


def bearer_token(headers: Headers) -> str:
    values: list[str] = headers.getlist("authorization")
    if len(values) != 1:
        return ""
    parts = values[0].split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or "," in parts[1]:
        return ""
    return parts[1]


async def check_agent_token(token: str, authenticate: TokenVerifier) -> Response:
    """Return a transport status without disclosing account details."""
    headers = {"Cache-Control": "no-store"}
    try:
        if token and await authenticate(token):
            return Response(status_code=204, headers=headers)
    except DependencyUnavailableError:
        return Response(status_code=503, headers=headers)
    except DEPENDENCY_TRANSPORT_ERRORS:
        return Response(status_code=503, headers=headers)
    return Response(status_code=401, headers={**headers, "WWW-Authenticate": "Bearer"})


class MCPAgentAuth:
    """Authenticate the MCP request before it reaches the transport handler.

    Verify requests to the Council Service itself as well as gateway traffic.
    The request-local token is authoritative for tool handlers, including when
    a migrated client still sends a legacy payload token.
    """

    def __init__(self, app: ASGIApp, *, authenticate: TokenVerifier, mcp_path: str):
        self.app = app
        self.authenticate = authenticate
        self.mcp_path = mcp_path.rstrip("/")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"].rstrip("/")
        root = scope.get("root_path", "").rstrip("/")
        if root and path.startswith(root + "/"):
            path = path[len(root) :]
        if path != self.mcp_path:
            await self.app(scope, receive, send)
            return

        token = bearer_token(Headers(scope=scope))
        response = await check_agent_token(token, self.authenticate)
        if response.status_code != 204:
            await response(scope, receive, send)
            return

        marker = request_agent_token.set(token)
        try:
            await self.app(scope, receive, send)
        finally:
            request_agent_token.reset(marker)
