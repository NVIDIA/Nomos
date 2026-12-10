# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared Streamable HTTP JSON-RPC client and SSE payload helpers."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_MCP_HTTP_TIMEOUT = httpx.Timeout(30.0, read=300.0)


def iter_sse_json_events(
    response_body: bytes,
    *,
    best_effort: bool = False,
) -> list[dict[str, Any]]:
    """Decode JSON-RPC dict events from text/event-stream ``data:`` frames."""
    text = response_body.decode("utf-8", errors="replace")
    events: list[dict[str, Any]] = []
    data_lines: list[str] = []

    def flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines).strip()
        data_lines.clear()
        if not raw or raw == "[DONE]":
            return
        try:
            parsed = json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            if best_effort:
                return
            raise
        if isinstance(parsed, dict):
            events.append(parsed)

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for line in normalized.split("\n"):
        if line == "":
            flush()
        elif line.startswith(":"):
            continue
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    flush()
    return events


def extract_jsonrpc_result(
    response_body: bytes,
    content_type: str,
    *,
    request_id: int,
) -> dict[str, Any]:
    """Extract and validate a JSON-RPC 2.0 ``result`` object by request id."""
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type == "text/event-stream":
        messages = iter_sse_json_events(response_body)
    else:
        parsed = json.loads(response_body.decode("utf-8", errors="replace"))
        messages = [parsed] if isinstance(parsed, dict) else []

    for message in messages:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ValueError("invalid MCP JSON-RPC response")
        if type(message.get("id")) is int and message["id"] == request_id:
            if "error" in message:
                raise ValueError(f"MCP JSON-RPC error: {message['error']}")
            rpc_result = message.get("result")
            if not isinstance(rpc_result, dict):
                raise ValueError("unsuccessful MCP response")
            return rpc_result
    raise ValueError("missing MCP response")


def extract_mcp_result_payload(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract a JSON dict payload from ``structuredContent`` or ``content[*].text``."""
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and structured:
        # Low-level / NAT servers wrap scalar `-> str` tool outputs as {"result": "<JSON>"}.
        if set(structured.keys()) == {"result"}:
            inner = structured["result"]
            if isinstance(inner, dict):
                return inner
            if isinstance(inner, str) and inner:
                try:
                    decoded = json.loads(inner)
                except (ValueError, json.JSONDecodeError):
                    decoded = None
                if isinstance(decoded, dict):
                    return decoded
        else:
            return structured

    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if not isinstance(text, str) or not text:
                continue
            try:
                payload = json.loads(text)
            except (ValueError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                return payload
    return None


def rpc_result_to_namespace(rpc_result: Mapping[str, Any]) -> SimpleNamespace:
    """Adapt a JSON-RPC ``tools/call`` dict to ``content[0].text`` attribute shape."""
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


async def call_mcp_tool_http(
    client: httpx.AsyncClient,
    mcp_url: str,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
    client_name: str = "nomos-client",
    client_version: str = "1.0",
    timeout: float | httpx.Timeout | None = None,
) -> dict[str, Any]:
    """Execute initialize -> initialized -> tools/call over a pooled httpx.AsyncClient.

    Drains every response body so httpcore returns HTTP/1.1 sockets to the pool.
    """
    base_headers = {
        **(dict(headers) if headers else {}),
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
    }
    post_kwargs: dict[str, Any] = {}
    if timeout is not None:
        post_kwargs["timeout"] = timeout

    init_resp = await client.post(
        mcp_url,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": client_name, "version": client_version},
            },
        },
        headers=base_headers,
        **post_kwargs,
    )
    await init_resp.aread()
    init_resp.raise_for_status()
    init_result = extract_jsonrpc_result(
        init_resp.content,
        init_resp.headers.get("content-type", ""),
        request_id=1,
    )
    negotiated_version = str(init_result.get("protocolVersion") or MCP_PROTOCOL_VERSION)
    session_id = init_resp.headers.get("mcp-session-id", "").strip()

    session_headers = {
        **base_headers,
        "MCP-Protocol-Version": negotiated_version,
    }
    if session_id:
        session_headers["Mcp-Session-Id"] = session_id

    try:
        notif_resp = await client.post(
            mcp_url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=session_headers,
            **post_kwargs,
        )
        await notif_resp.aread()
        notif_resp.raise_for_status()

        call_resp = await client.post(
            mcp_url,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": dict(arguments)},
            },
            headers=session_headers,
            **post_kwargs,
        )
        await call_resp.aread()
        call_resp.raise_for_status()
    finally:
        if session_id:
            delete_headers = {
                **(dict(headers) if headers else {}),
                "MCP-Protocol-Version": negotiated_version,
                "Mcp-Session-Id": session_id,
            }
            try:
                del_resp = await client.delete(mcp_url, headers=delete_headers, timeout=2.0)
                await del_resp.aread()
            except httpx.HTTPError:
                logger.debug("MCP session DELETE ignored error", exc_info=True)

    return extract_jsonrpc_result(
        call_resp.content,
        call_resp.headers.get("content-type", ""),
        request_id=2,
    )
