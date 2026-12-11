# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Async gRPC proxy for the Nomos council MCP service."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlparse

import grpc
import httpx
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Struct

from nomos.grpc.mcp_client import MCPToolClient, StreamableHttpMCPClient
from nomos.grpc.v1 import council_pb2, council_pb2_grpc
from nomos.strict_json import strict_json_loads
from nomos_runtime import (
    ClientTLSConfig,
    ServerTLSConfig,
    listener_tls_mode,
    require_secure_url,
    require_strict_listener,
    strict_transport_profile,
)

logger = logging.getLogger(__name__)

RPC_TO_MCP_TOOL = {
    "Authorize": "council_authorize",
    "ProposeIntent": "council_propose_intent",
    "CheckStatus": "council_check_status",
    "PendingApprovals": "council_pending_approvals",
    "GetPublicKey": "council_get_public_key",
    "CheckWritStatus": "council_check_writ_status",
}
ALLOWED_TOOLS = frozenset(RPC_TO_MCP_TOOL.values())


class CouncilGrpcProxy(council_pb2_grpc.CouncilProxyServicer):
    """gRPC servicer that forwards calls to council MCP tools."""

    def __init__(
        self,
        client: MCPToolClient,
        mcp_url: str,
        *,
        health_probe: Callable[[], Awaitable[None]] | None = None,
    ):
        self._client = client
        self._mcp_url = mcp_url
        self._health_probe = health_probe

    async def Authorize(self, request, context):
        return await self._call_known_tool("Authorize", request, context)

    async def ProposeIntent(self, request, context):
        return await self._call_known_tool("ProposeIntent", request, context)

    async def CheckStatus(self, request, context):
        return await self._call_known_tool("CheckStatus", request, context)

    async def PendingApprovals(self, request, context):
        return await self._call_known_tool("PendingApprovals", request, context)

    async def GetPublicKey(self, request, context):
        return await self._call_known_tool("GetPublicKey", request, context)

    async def CheckWritStatus(self, request, context):
        return await self._call_known_tool("CheckWritStatus", request, context)

    async def CallTool(self, request, context):
        tool_name = request.tool_name.strip()
        if tool_name not in ALLOWED_TOOLS:
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"tool {tool_name!r} is not exposed by this gRPC proxy",
            )
            raise AssertionError("context.abort returned unexpectedly")
        arguments = await _arguments_from_request(request, context)
        return await self._call_mcp_tool(tool_name, arguments, context)

    async def Health(self, request, context):
        try:
            if self._health_probe is None:
                await self._client.call_tool("council_get_public_key", {})
            else:
                await self._health_probe()
        except Exception as exc:
            return council_pb2.HealthResponse(
                ok=False,
                mcp_url=self._mcp_url,
                error=f"MCP health check failed: {exc}",
            )
        return council_pb2.HealthResponse(ok=True, mcp_url=self._mcp_url)

    async def _call_known_tool(self, rpc_name: str, request, context):
        arguments = await _arguments_from_request(request, context)
        return await self._call_mcp_tool(RPC_TO_MCP_TOOL[rpc_name], arguments, context)

    async def _call_mcp_tool(self, tool_name: str, arguments: Mapping[str, Any], context):
        try:
            result = await self._client.call_tool(tool_name, arguments)
        except Exception as exc:
            logger.exception("MCP tool %s failed", tool_name)
            await context.abort(
                grpc.StatusCode.UNAVAILABLE,
                f"MCP tool {tool_name!r} failed: {exc}",
            )
            raise AssertionError("context.abort returned unexpectedly") from None

        try:
            result_struct = Struct()
            ParseDict(result.data, result_struct)
            raw_json = result.raw_json or json.dumps(result.data, separators=(",", ":"))
            response_cls = council_pb2.CouncilToolResponse  # type: ignore[attr-defined]
            return response_cls(
                tool_name=tool_name,
                result=result_struct,
                raw_json=raw_json,
            )
        except Exception as exc:
            logger.exception("Failed to encode gRPC response for %s", tool_name)
            await context.abort(
                grpc.StatusCode.INTERNAL,
                f"MCP tool {tool_name!r} returned an unencodable result: {exc}",
            )
            raise AssertionError("context.abort returned unexpectedly") from None


async def _arguments_from_request(request, context) -> dict[str, Any]:
    raw_json = getattr(request, "raw_json", "").strip()
    if raw_json:
        try:
            parsed = strict_json_loads(raw_json)
        except (ValueError, RecursionError) as exc:
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"raw_json must be a JSON object: {exc}",
            )
            raise AssertionError("context.abort returned unexpectedly") from None
        if not isinstance(parsed, dict):
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "raw_json must decode to a JSON object",
            )
            raise AssertionError("context.abort returned unexpectedly")
        return parsed

    data = MessageToDict(request.arguments, preserving_proto_field_name=True)
    if not isinstance(data, dict):
        await context.abort(
            grpc.StatusCode.INVALID_ARGUMENT,
            "arguments must be a JSON object",
        )
        raise AssertionError("context.abort returned unexpectedly")
    return data


async def serve(
    *,
    mcp_url: str,
    host: str,
    port: int,
) -> None:
    outbound_tls = ClientTLSConfig.from_env("COUNCIL_MCP")
    listener_tls = ServerTLSConfig.from_env("COUNCIL_GRPC")
    strict = strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE"))
    require_secure_url(mcp_url, tls=outbound_tls, label="COUNCIL_MCP_URL", strict=strict)
    require_strict_listener(listener_tls, label="Council gRPC listener", strict=strict)
    agent_bearer = os.environ.get("COUNCIL_MCP_AUTH_MODE", "proxy") == "agent"
    proxy_token = "" if agent_bearer else os.environ.get("COUNCIL_MCP_PROXY_TOKEN", "").strip()
    # require_secure_url() above already rejects http:// whenever TLS is enabled
    # or the profile is strict, so reaching this point with a plaintext URL means
    # the development profile deliberately selected plaintext. Warn rather than
    # refuse: the stock chart and the Compose stack both render http:// together
    # with a proxy token, and refusing left the gRPC proxy unable to start on the
    # default deployment path.
    if proxy_token and urlparse(mcp_url).scheme.lower() != "https":
        logger.warning(
            "COUNCIL_MCP_PROXY_TOKEN is being sent in cleartext to %s; "
            "this is supported only in the development profile",
            mcp_url,
        )
    server = grpc.aio.server()
    # Tag outbound MCP traffic with the gRPC source so the council monitor
    # can attribute calls in the dashboard. The header is informational and
    # ignored by the council itself; only the monitor proxy reads it.
    headers = {"X-Council-Source": "grpc"}
    # When the upstream is the monitor proxy with MCP-auth enabled, forward
    # the configured Bearer token so internal gRPC traffic isn't blocked.
    if proxy_token:
        headers["Authorization"] = f"Bearer {proxy_token}"
    client = StreamableHttpMCPClient(
        mcp_url, headers=headers, tls=outbound_tls, agent_bearer=agent_bearer
    )

    async def check_http_health() -> None:
        base = mcp_url.rsplit("/mcp", 1)[0]
        verify = outbound_tls.ssl_context() if outbound_tls.enabled else True
        async with httpx.AsyncClient(timeout=3.0, verify=verify) as http:
            response = await http.get(base + "/health")
            if response.status_code == 404:
                response = await http.get(base + "/healthz")
            response.raise_for_status()

    council_pb2_grpc.add_CouncilProxyServicer_to_server(
        CouncilGrpcProxy(
            client, mcp_url=mcp_url, health_probe=check_http_health if agent_bearer else None
        ),
        server,
    )
    bind_target = f"{host}:{port}"
    if listener_tls.enabled:
        bound_port = server.add_secure_port(
            bind_target,
            listener_tls.grpc_server_credentials(),
        )
    else:
        bound_port = server.add_insecure_port(bind_target)
    if bound_port == 0:
        raise RuntimeError(f"failed to bind gRPC council proxy on {bind_target}")

    await server.start()
    logger.info(
        "Council gRPC proxy listening on %s (%s); forwarding to %s",
        bind_target,
        listener_tls_mode(listener_tls),
        mcp_url,
    )
    await server.wait_for_termination()


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "")
    if not value:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc


def main() -> None:
    logging.basicConfig(
        level=getattr(logging, os.environ.get("COUNCIL_GRPC_LOG_LEVEL", "INFO")),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    asyncio.run(
        serve(
            mcp_url=os.environ.get("COUNCIL_MCP_URL", "http://localhost:9900/mcp"),
            host=os.environ.get("COUNCIL_GRPC_HOST", "127.0.0.1"),
            port=_env_int("COUNCIL_GRPC_PORT", 9904),
        )
    )


if __name__ == "__main__":
    main()
