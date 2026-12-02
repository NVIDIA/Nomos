# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Private stateless Council MCP client for the raw ledger read tools."""

from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit

import httpx

READ_TIMEOUT_SECONDS = 15
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
PROTOCOL_VERSION = "2025-03-26"


def ledger_mcp_endpoint(origin: str) -> str:
    parsed = urlsplit(origin)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Council ledger URL must be an HTTP(S) origin without credentials")
    return origin.rstrip("/") + "/mcp"


def _rpc_result(data: bytes, content_type: str, request_id: int) -> dict:
    """Read one bounded JSON-RPC response, including the council's SSE framing."""
    if content_type.split(";", 1)[0] == "text/event-stream":
        messages = []
        event_data = []
        for line in [*data.decode("utf-8").splitlines(), ""]:
            if line.startswith("data:"):
                event_data.append(line[5:].removeprefix(" "))
            elif not line and event_data:
                messages.append(json.loads("\n".join(event_data)))
                event_data = []
    else:
        messages = [json.loads(data)]
    for message in messages:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ValueError("invalid MCP response")
        if type(message.get("id")) is int and message["id"] == request_id:
            if "error" in message or not isinstance(message.get("result"), dict):
                raise ValueError("unsuccessful MCP response")
            return message["result"]
    raise ValueError("missing MCP response")


async def read_ledger_tool(
    client: httpx.AsyncClient,
    endpoint: str,
    tool: str,
    fields: dict,
    *,
    ledger_read_token: str,
    client_name: str,
    timeout_seconds: float = READ_TIMEOUT_SECONDS,
    response_limit: int = MAX_RESPONSE_BYTES,
) -> dict:
    """Send the credential only in a raw ledger tool's arguments."""
    if tool not in {"council_ledger_page", "council_ledger_get"}:
        raise ValueError("Unsupported Council ledger tool")
    if not ledger_read_token:
        raise ValueError("Council ledger read credential is required")

    async def rpc(body: dict) -> dict:
        async with client.stream(
            "POST",
            endpoint,
            json={"jsonrpc": "2.0", **body},
            headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": PROTOCOL_VERSION,
            },
            auth=None,
            follow_redirects=False,
            timeout=timeout_seconds,
        ) as response:
            response.raise_for_status()
            # Nomos's StatelessMCPWorker is required for requests to reach any replica.
            if response.headers.get("mcp-session-id"):
                raise ValueError("stateful MCP council is unsupported")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > response_limit:
                    raise ValueError("council response exceeds 8 MiB limit")
            if "id" not in body:
                return {}
            return _rpc_result(data, response.headers.get("content-type", ""), body["id"])

    async with asyncio.timeout(timeout_seconds):
        initialized = await rpc(
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": client_name, "version": "1"},
                },
            }
        )
        if initialized.get("protocolVersion") != PROTOCOL_VERSION:
            raise ValueError("unsupported MCP protocol")
        await rpc({"method": "notifications/initialized"})
        result = await rpc(
            {
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": tool,
                    "arguments": {**fields, "ledger_read_token": ledger_read_token},
                },
            }
        )
    content = result.get("content")
    if result.get("isError") or not isinstance(content, list) or len(content) != 1:
        raise ValueError("unsuccessful ledger tool response")
    if not isinstance(content[0], dict) or content[0].get("type") != "text":
        raise ValueError("missing ledger tool text")
    payload = json.loads(content[0]["text"])
    if not isinstance(payload, dict) or payload.get("error"):
        raise ValueError("invalid ledger tool result")
    return payload
