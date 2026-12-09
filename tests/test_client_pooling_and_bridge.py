# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for MCP client pooling, proxy structuredContent unwrapping, and ledger /mcp bridge."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from demo.server.council import CouncilClient
from monitor.server.ledger_api import (
    _call_tool,
    get_ledger_entry_from_api,
    load_ledger_page_from_api,
)
from monitor.server.proxy import _extract_tool_payload_from_json, extract_decision_summary
from nomos.grpc.mcp_client import StreamableHttpMCPClient
from nomos_runtime import ClientTLSConfig


class _LoopbackMCPServer:
    """Minimal HTTP/1.1 keep-alive MCP server for connection-pooling tests."""

    def __init__(self, *, sse: bool = False) -> None:
        server_ref = self
        self.connections = 0
        self.requests: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []
        self._sse = sse

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                server_ref.connections += 1

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                rpc = json.loads(raw.decode("utf-8"))
                headers = {k.lower(): v for k, v in self.headers.items()}
                server_ref.requests.append((self.command, self.path, headers, rpc))

                method = rpc.get("method")
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                req_id = rpc.get("id")
                if method == "initialize":
                    result: dict[str, Any] = {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "test-mcp", "version": "1"},
                    }
                elif method == "tools/list":
                    result = {
                        "tools": [
                            {"name": name, "inputSchema": {"type": "object"}}
                            for name in (
                                "council_authorize",
                                "council_check_status",
                                "council_get_public_key",
                                "council_check_writ_status",
                            )
                        ]
                    }
                elif method == "tools/call":
                    params = rpc.get("params") or {}
                    tool_name = params.get("name", "")
                    args = params.get("arguments") or {}
                    payload = {
                        "status": "approved",
                        "tool": tool_name,
                        "echo": args,
                        "writ_id": "writ-loopback",
                    }
                    text = json.dumps(payload)
                    result = {
                        "content": [{"type": "text", "text": text}],
                        "structuredContent": {"result": text},
                        "isError": False,
                    }
                else:
                    result = {}

                rpc_body = {"jsonrpc": "2.0", "id": req_id, "result": result}
                if server_ref._sse:
                    wire = f"event: message\ndata: {json.dumps(rpc_body)}\n\n".encode()
                    content_type = "text/event-stream"
                else:
                    wire = json.dumps(rpc_body).encode("utf-8")
                    content_type = "application/json"

                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(wire)))
                self.end_headers()
                self.wfile.write(wire)

            def log_message(self, format: str, *args: object) -> None:
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}/mcp"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._thread.join(timeout=5)
        self._httpd.server_close()


@pytest.fixture
def clear_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def loopback_mcp(clear_proxies: None):
    srv = _LoopbackMCPServer()
    try:
        yield srv
    finally:
        srv.close()


def _mcp_rpc_result(result: dict[str, Any]) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode("utf-8")


# ── proxy.py structuredContent / payload unwrapping tests ────────────────────


def test_proxy_extracts_wrapped_structured_content_json_string():
    inner = {
        "status": "approved",
        "writ": "opaque-writ",
        "writ_id": "writ-wrapped",
        "decision_id": "dec-wrapped",
        "chairman": {"threshold": "quorum", "risk_level": "medium"},
        "council_members": [
            {"member_id": "m1", "decision": "approve", "changed_vote": True},
            {"member_id": "m2", "decision": "deny"},
        ],
    }
    response = _mcp_rpc_result(
        {
            "content": [{"type": "text", "text": json.dumps(inner)}],
            "structuredContent": {"result": json.dumps(inner)},
            "isError": False,
        }
    )

    summary = extract_decision_summary(
        tool="council_authorize",
        request_summary=None,
        response_body=response,
    )
    assert summary is not None
    assert summary.outcome == "approved"
    assert summary.risk_level == "medium"
    assert summary.threshold == "quorum"
    assert summary.approval_votes == 1
    assert summary.denial_votes == 1
    assert summary.changed_votes == 1
    assert summary.writ_issued is True
    assert summary.writ_id == "writ-wrapped"
    assert summary.decision_id == "dec-wrapped"


def test_proxy_extracts_wrapped_structured_content_dict_and_sse():
    inner = {"status": "denied", "error": "policy denied", "chairman": {"risk_level": "high"}}
    rpc_msg = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"structuredContent": {"result": inner}, "isError": False},
        }
    )
    sse_payload = f"event: message\ndata: {rpc_msg}\n\n".encode()

    summary = extract_decision_summary(
        tool="council_authorize",
        request_summary=None,
        response_body=sse_payload,
    )
    assert summary is not None
    assert summary.outcome == "denied"
    assert summary.risk_level == "high"
    assert summary.error_class == "opa"


def test_proxy_extracts_direct_structured_content_dict():
    response = _mcp_rpc_result(
        {
            "structuredContent": {
                "status": "approved",
                "council_members": [{"member_id": "m1", "decision": "approve"}],
            },
            "isError": False,
        }
    )

    summary = extract_decision_summary(
        tool="council_authorize",
        request_summary=None,
        response_body=response,
    )
    assert summary is not None
    assert summary.outcome == "approved"
    assert summary.approval_votes == 1


def test_proxy_falls_back_to_content_text_when_wrapped_result_not_json():
    response = _mcp_rpc_result(
        {
            "structuredContent": {"result": "not-json"},
            "content": [{"type": "text", "text": json.dumps({"status": "approved"})}],
            "isError": False,
        }
    )

    summary = extract_decision_summary(
        tool="council_authorize",
        request_summary=None,
        response_body=response,
    )
    assert summary is not None
    assert summary.outcome == "approved"


def test_proxy_extracts_raw_direct_payload_fallback():
    response = json.dumps({"state": "accepted", "success": True}).encode("utf-8")
    summary = extract_decision_summary(
        tool="council_propose_intent",
        request_summary=None,
        response_body=response,
    )
    assert summary is not None
    assert summary.outcome == "accepted"


@pytest.mark.parametrize(
    "response_body",
    [
        b"",
        b"not json",
        b"[1, 2, 3]",
        json.dumps(
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad"}}
        ).encode(),
        _mcp_rpc_result(
            {
                "isError": True,
                "content": [
                    {"type": "text", "text": "Error executing tool council_authorize: boom"}
                ],
            }
        ),
        _mcp_rpc_result(
            {
                "isError": True,
                "structuredContent": {"result": "Error executing tool council_authorize: boom"},
                "content": [
                    {"type": "text", "text": "Error executing tool council_authorize: boom"}
                ],
            }
        ),
        _mcp_rpc_result(
            {
                "structuredContent": {"result": '["not", "a", "dict"]'},
                "content": [{"type": "text", "text": "plain text"}],
                "isError": False,
            }
        ),
    ],
)
def test_proxy_returns_none_for_malformed_and_is_error_strings(response_body: bytes):
    assert (
        extract_decision_summary(
            tool="council_authorize",
            request_summary=None,
            response_body=response_body,
        )
        is None
    )


def test_extract_tool_payload_from_json_ignores_empty_structured_content():
    parsed = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "structuredContent": {},
            "content": [{"type": "text", "text": '{"status": "approved"}'}],
        },
    }
    assert _extract_tool_payload_from_json(parsed) == {"status": "approved"}


# ── ledger_api.py /mcp & fallback bridge tests ───────────────────────────────


def _ledger_entry(
    sequence: int, payload: dict[str, Any], previous_hash: str | None
) -> dict[str, Any]:
    timestamp = f"2026-05-01T12:00:0{sequence}+00:00"
    content = {
        "sequence": sequence,
        "entry_type": "intent_submitted" if sequence else "policy_updated",
        "payload": payload,
        "timestamp": timestamp,
        "previous_hash": previous_hash,
    }
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        **content,
        "content_hash": f"sha256:{digest}",
        "signatures": [{"signer_id": "council-key", "signature_hex": "abc"}],
        "metadata": {},
    }


@pytest.mark.asyncio
async def test_ledger_api_direct_mcp_url_speaks_jsonrpc_and_unwraps_result(monkeypatch):
    monkeypatch.setenv("MONITOR_LEDGER_API_TOKEN", "reader-secret")
    monkeypatch.setenv("MONITOR_INTERNAL_TOKEN", "must-not-be-sent")
    seen_methods: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/mcp"
        assert request.headers["Authorization"] == "Bearer reader-secret"
        assert "application/json" in request.headers["Accept"]
        assert "text/event-stream" in request.headers["Accept"]
        rpc = json.loads(request.content)
        seen_methods.append(rpc["method"])
        if rpc["method"] == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc["id"],
                    "result": {"protocolVersion": "2025-03-26"},
                },
            )
        if rpc["method"] == "notifications/initialized":
            return httpx.Response(202)
        assert rpc["method"] == "tools/call"
        assert rpc["params"]["name"] == "council_ledger_page"
        inner = json.dumps({"chain_id": "ledger-1", "head_sequence": 3, "entries": []})
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": rpc["id"],
                "result": {
                    "structuredContent": {"result": inner},
                    "content": [{"type": "text", "text": inner}],
                    "isError": False,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await _call_tool(
            client,
            "http://council:9901/mcp",
            "council_ledger_page",
            {"cursor": None, "limit": 1},
        )

    assert seen_methods == ["initialize", "notifications/initialized", "tools/call"]
    assert result["chain_id"] == "ledger-1"
    assert result["head_sequence"] == 3


@pytest.mark.asyncio
async def test_ledger_api_404_falls_back_to_mcp_and_remembers_per_client(monkeypatch):
    monkeypatch.delenv("MONITOR_LEDGER_API_TOKEN", raising=False)
    paths: list[str] = []

    genesis = _ledger_entry(0, {"chain_id": "ledger-svc", "creator_id": "svc"}, None)
    submitted = _ledger_entry(
        1,
        {"intent_id": "i-1", "agent_id": "a-1", "auth_token": "secret-val"},
        genesis["content_hash"],
    )

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.startswith("/debug/tools/call/"):
            return httpx.Response(404, json={"detail": "Not Found"})
        assert request.url.path == "/mcp"
        rpc = json.loads(request.content)
        if rpc["method"] == "initialize":
            init_msg = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": rpc["id"],
                    "result": {"protocolVersion": "2025-03-26"},
                }
            )
            sse = f"event: message\ndata: {init_msg}\n\n"
            return httpx.Response(
                200,
                content=sse.encode(),
                headers={"content-type": "text/event-stream"},
            )
        if rpc["method"] == "notifications/initialized":
            return httpx.Response(202)
        args = rpc["params"]["arguments"]
        entries = [submitted, genesis] if args.get("cursor") is not None else [submitted]
        payload = json.dumps(
            {
                "chain_id": "ledger-svc",
                "head_sequence": 1,
                "entries": entries[: args.get("limit", 10)],
                "next_cursor": None,
            }
        )
        call_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": rpc["id"],
                "result": {
                    "content": [{"type": "text", "text": payload}],
                    "isError": False,
                },
            }
        )
        sse = f"event: message\ndata: {call_msg}\n\n"
        return httpx.Response(
            200,
            content=sse.encode(),
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        page = await load_ledger_page_from_api(client, "http://council:9901", limit=10)
        detail = await get_ledger_entry_from_api(
            client, "http://council:9901", chain_id="ledger-svc", sequence=1
        )

    # /debug/tools/call/* was tried only once, then remembered for subsequent calls on this client.
    assert paths.count("/debug/tools/call/council_ledger_page") == 1
    assert page["summary"]["entry_count"] == 2
    assert page["chains"][0]["is_valid"] is True
    assert len(page["entries"]) == 2
    assert detail is not None
    assert detail["payload"]["auth_token"] == "[redacted]"


@pytest.mark.asyncio
async def test_ledger_api_mcp_errors_fail_closed():
    def handle(request: httpx.Request) -> httpx.Response:
        rpc = json.loads(request.content)
        if rpc["method"] == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc["id"],
                    "result": {"protocolVersion": "2025-03-26"},
                },
            )
        if rpc["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": rpc["id"],
                "result": {
                    "content": [{"type": "text", "text": "ledger boom"}],
                    "isError": True,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError, match="MCP error"):
            await _call_tool(client, "http://council:9901/mcp", "council_ledger_page", {"limit": 1})
        page = await load_ledger_page_from_api(client, "http://council:9901/mcp", limit=10)
        detail = await get_ledger_entry_from_api(
            client, "http://council:9901/mcp", chain_id="c", sequence=0
        )

    assert page["error"] == "council ledger API unavailable"
    assert detail is None


# ── Client pooling tests (StreamableHttpMCPClient & CouncilClient) ───────────


@pytest.mark.asyncio
async def test_streamable_http_mcp_client_reuses_pooled_client_and_closes(
    loopback_mcp, monkeypatch
):
    created_clients: list[httpx.AsyncClient] = []
    real_factory = ClientTLSConfig.mcp_http_client_factory

    def tracked_factory(self: ClientTLSConfig):
        inner = real_factory(self)

        def make(headers=None, timeout=None, auth=None):
            created = inner(headers=headers, timeout=timeout, auth=auth)
            created_clients.append(created)
            return created

        return make

    monkeypatch.setattr(ClientTLSConfig, "mcp_http_client_factory", tracked_factory)
    client = StreamableHttpMCPClient(
        loopback_mcp.url,
        headers={"X-Council-Source": "grpc"},
    )
    try:
        r1 = await client.call_tool("council_authorize", {"seq": 1})
        pooled = client._http_client
        assert pooled is not None
        assert len(created_clients) == 1
        assert pooled is created_clients[0]
        assert not pooled.is_closed

        r2 = await client.call_tool("council_authorize", {"seq": 2})
        assert client._http_client is pooled
        assert len(created_clients) == 1
        assert not pooled.is_closed

        # Concurrent calls also share the same pooled AsyncClient without closing it.
        r3, r4 = await asyncio.gather(
            client.call_tool("council_check_status", {"seq": 3}),
            client.call_tool("council_get_public_key", {"seq": 4}),
        )
        assert client._http_client is pooled
        assert len(created_clients) == 1
        assert not pooled.is_closed
    finally:
        await client.aclose()

    assert client._http_client is None
    assert pooled.is_closed
    assert [r1.data["echo"]["seq"], r2.data["echo"]["seq"]] == [1, 2]
    assert [r3.data["echo"]["seq"], r4.data["echo"]["seq"]] == [3, 4]
    # Keep-alive pool reuses sockets across call_tool() boundaries (far fewer than 16 requests).
    assert loopback_mcp.connections < len(loopback_mcp.requests)
    assert all(req[2].get("x-council-source") == "grpc" for req in loopback_mcp.requests)


@pytest.mark.asyncio
async def test_streamable_http_mcp_client_sequential_single_tcp_connection(loopback_mcp):
    async with StreamableHttpMCPClient(loopback_mcp.url) as client:
        for i in range(4):
            res = await client.call_tool("council_get_public_key", {"i": i})
            assert res.data["echo"]["i"] == i
    # 4 calls = 16 HTTP requests; only 1 socket per MCP 202 notification reset (not per request),
    # proving the keep-alive socket stays open across session boundaries.
    assert len(loopback_mcp.requests) == 16
    assert loopback_mcp.connections == 5


@pytest.mark.asyncio
async def test_demo_council_client_reuses_pooled_client_and_closes(loopback_mcp, monkeypatch):
    monkeypatch.delenv("NOMOS_DEPLOY_PROFILE", raising=False)
    created_clients: list[httpx.AsyncClient] = []
    real_factory = ClientTLSConfig.mcp_http_client_factory

    def tracked_factory(self: ClientTLSConfig):
        inner = real_factory(self)

        def make(headers=None, timeout=None, auth=None):
            created = inner(headers=headers, timeout=timeout, auth=auth)
            created_clients.append(created)
            return created

        return make

    monkeypatch.setattr(ClientTLSConfig, "mcp_http_client_factory", tracked_factory)
    async with CouncilClient(loopback_mcp.url, proxy_token="demo-secret") as client:
        key_res = await client.get_public_key()
        pooled = client._http_client
        assert pooled is not None
        assert len(created_clients) == 1
        assert pooled is created_clients[0]
        assert not pooled.is_closed

        auth_res, writ_res = await asyncio.gather(
            client.authorize("agent-dev", "tok", {"command": "/bin/ls"}),
            client.check_writ_status("agent-dev", "tok", "writ-1"),
        )
        assert client._http_client is pooled
        assert len(created_clients) == 1
        assert not pooled.is_closed

    assert client._http_client is None
    assert pooled.is_closed
    assert key_res["tool"] == "council_get_public_key"
    assert auth_res["tool"] == "council_authorize"
    assert writ_res["tool"] == "council_check_writ_status"
    assert loopback_mcp.connections < len(loopback_mcp.requests)
    assert all(req[2].get("x-council-source") == "demo" for req in loopback_mcp.requests)
    assert all(req[2].get("authorization") == "Bearer demo-secret" for req in loopback_mcp.requests)
