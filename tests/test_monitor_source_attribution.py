# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise Council MCP authentication and source attribution for bundled clients."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from nomos_runtime import ClientTLSConfig


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["demo", "grpc"])
@pytest.mark.parametrize("reject", [False, True])
async def test_client_uses_agent_bearer_from_mcp_initialization(monkeypatch, source, reject):
    from demo.server.council import CouncilClient
    from nomos.grpc.mcp_client import MCPAuthenticationError, StreamableHttpMCPClient

    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "dev")
    endpoint = "https://council.test/mcp"
    credential = f"fixture-{source}-agent"
    calls = []

    def handle(request):
        assert str(request.url) == endpoint
        assert request.headers["X-Council-Source"] == source
        assert request.headers["Authorization"] == f"Bearer {credential}"
        if request.method == "GET":
            return httpx.Response(405)
        body = json.loads(request.content)
        calls.append(body)
        if reject:
            return httpx.Response(401)
        if body["method"] == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }
        elif body["method"] == "notifications/initialized":
            return httpx.Response(202)
        elif body["method"] == "tools/list":
            result = {"tools": [{"name": "council_authorize", "inputSchema": {"type": "object"}}]}
        else:
            assert body["method"] == "tools/call"
            result = {"content": [{"type": "text", "text": '{"ok": true}'}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    def transport_factory(_tls, *, trust_env=True):
        return lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(handle), trust_env=trust_env, **kwargs
        )

    monkeypatch.setattr(ClientTLSConfig, "mcp_http_client_factory", transport_factory)
    intent = {"description": "Review the proposed call"}
    arguments = {**intent, "agent_id": "fixture-agent"}
    if source == "demo":
        call = CouncilClient(endpoint).authorize("fixture-agent", credential, intent)
        rejected = pytest.raises(RuntimeError, match="401")
    else:
        call = StreamableHttpMCPClient(endpoint, headers={"X-Council-Source": source}).call_tool(
            "council_authorize", {**arguments, "auth_token": credential}
        )
        rejected = pytest.raises(MCPAuthenticationError, match="rejected the agent credentials")

    if reject:
        with rejected:
            await call
        assert [body["method"] for body in calls] == ["initialize"]
    else:
        result = await call
        assert (result if source == "demo" else result.data) == {"ok": True}
        session_calls = [body for body in calls if body["method"] != "tools/list"]
        assert [body["method"] for body in session_calls] == [
            "initialize",
            "notifications/initialized",
            "tools/call",
        ]
        assert session_calls[-1]["params"] == {"name": "council_authorize", "arguments": arguments}


def test_demo_council_client_summarizes_exception_groups():
    import demo.server.council as council

    exc = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [ConnectionError("connection refused"), TimeoutError("timed out")],
    )

    assert council._summarize_exception(exc) == (
        "unhandled errors in a TaskGroup (2 sub-exception(s)): "
        "ConnectionError: connection refused | TimeoutError: timed out"
    )


def test_demo_council_client_parses_object_tool_payload():
    import demo.server.council as council

    result = SimpleNamespace(content=[SimpleNamespace(text='{"ok": true}')])

    assert council._parse_tool_text(result) == {"ok": True}


@pytest.mark.parametrize("payload", ["[]", '"text"', "null", "1"])
def test_demo_council_client_rejects_non_object_tool_payload(payload):
    import demo.server.council as council

    result = SimpleNamespace(content=[SimpleNamespace(text=payload)])

    with pytest.raises(RuntimeError, match="non-object JSON payload"):
        council._parse_tool_text(result)
