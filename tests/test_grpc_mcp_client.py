# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest

from nomos.grpc.mcp_client import (
    MCPAuthenticationError,
    MCPResponseError,
    StreamableHttpMCPClient,
    parse_mcp_tool_result,
)


class _TextContent:
    def __init__(self, text: str):
        self.text = text


class _ToolResult:
    def __init__(self, text: str):
        self.content = [_TextContent(text)]


def test_parse_mcp_tool_result_preserves_json_object_and_raw_text():
    raw = json.dumps(
        {
            "status": "approved",
            "writ_id": "writ-123",
            "council_members": [{"member_id": "command-integrity", "decision": "approve"}],
        },
        separators=(",", ":"),
    )

    result = parse_mcp_tool_result(_ToolResult(raw))

    assert result.raw_json == raw
    assert result.data["status"] == "approved"
    assert result.data["council_members"][0]["member_id"] == "command-integrity"


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        '["valid json", "but not object"]',
        '"valid string but not object"',
    ],
)
def test_parse_mcp_tool_result_rejects_non_object_payloads(payload):
    with pytest.raises(MCPResponseError):
        parse_mcp_tool_result(_ToolResult(payload))


@pytest.mark.parametrize(
    "result",
    [
        object(),
        type("NoContent", (), {"content": []})(),
        type("NoText", (), {"content": [object()]})(),
    ],
)
def test_parse_mcp_tool_result_rejects_unexpected_shapes(result):
    with pytest.raises(MCPResponseError):
        parse_mcp_tool_result(result)


@pytest.mark.asyncio
async def test_streamable_http_mcp_client_aclose_noop_when_unused():
    client = StreamableHttpMCPClient("http://localhost:9901/mcp")
    await client.aclose()
    assert client._http_client is None


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{}, {"auth_token": ""}, {"auth_token": 123}])
async def test_client_rejects_missing_or_invalid_token_before_mcp_initialization(
    monkeypatch, arguments
):
    def unexpected_transport(*args, **kwargs):
        pytest.fail("Missing or invalid credentials must not reach the MCP transport")

    monkeypatch.setattr("nomos.grpc.mcp_client.call_mcp_tool_http", unexpected_transport)
    client = StreamableHttpMCPClient("https://council.test/mcp")
    with pytest.raises(MCPAuthenticationError, match="Agent credentials are required"):
        await client.call_tool("council_authorize", arguments)
