# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for stateless HTTP transport and sink cleanup in nomos.mcp_server.app."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
import yaml

from nomos.mcp_server import app as mcp_app
from nomos.mcp_server import delivery_trace
from nomos.mcp_server.delivery_trace import DeliverySink
from nomos.service import registry as service_registry
from nomos.service.council_service import CouncilService
from tests.fixtures.mcp_account import MCP_ACCOUNT_HEADERS, init_test_account


def _write_catalog(tmp_path) -> str:
    path = tmp_path / "catalog.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "shared": {
                    "require_auth": False,
                    "require_council_membership": True,
                    "llm_backends": {},
                    "members": [],
                    "opa": {"enabled": False},
                    "council_key_path": "",
                    "ledger_path": "",
                    "redis": {"host": ""},
                    "storage": {"mode": "redis"},
                },
                "councils": {"council-a": {}},
            }
        ),
        encoding="utf-8",
    )
    return str(path)


@asynccontextmanager
async def _run_asgi_lifespan(app):
    startup_complete = anyio.Event()
    shutdown_trigger = anyio.Event()
    startup_error: BaseException | None = None

    async def receive():
        if not startup_complete.is_set():
            return {"type": "lifespan.startup"}
        await shutdown_trigger.wait()
        return {"type": "lifespan.shutdown"}

    async def send(message):
        nonlocal startup_error
        msg_type = message["type"]
        if msg_type == "lifespan.startup.complete":
            startup_complete.set()
        elif msg_type == "lifespan.startup.failed":
            startup_error = RuntimeError(message.get("message", "lifespan startup failed"))
            startup_complete.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(app, {"type": "lifespan"}, receive, send)
        await startup_complete.wait()
        if startup_error is not None:
            raise startup_error
        try:
            yield
        finally:
            shutdown_trigger.set()


@pytest.mark.asyncio
async def test_mcp_server_enables_stateless_http(monkeypatch, tmp_path) -> None:
    """The server configures StreamableHTTPSessionManager in stateless SSE mode so any
    council replica can serve any request (horizontal scale-out, no session affinity)."""
    monkeypatch.setattr(CouncilService, "init_stores", init_test_account)
    monkeypatch.setattr(service_registry, "_registries", {})
    monkeypatch.delenv("NOMOS_DELIVERY_TRACE", raising=False)
    catalog = _write_catalog(tmp_path)

    _, session_manager = mcp_app.create_mcp_server(catalog, host="127.0.0.1")
    assert session_manager.stateless is True
    # Left False so responses stay SSE and the monitor's stream parsing is unaffected.
    assert session_manager.json_response is False

    app = mcp_app.create_asgi_app(catalog, host="127.0.0.1", port=9901)
    async with _run_asgi_lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:9901", headers=MCP_ACCOUNT_HEADERS
        ) as http:
            init_resp = await http.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-03-26",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "stateless-test", "version": "1.0"},
                    },
                },
            )
            assert init_resp.status_code == 200
            assert init_resp.headers["content-type"].startswith("text/event-stream")
            assert "mcp-session-id" not in {k.lower() for k in init_resp.headers}

            # Subsequent calls work without any session ID header.
            list_resp = await http.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-03-26",
                },
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert list_resp.status_code == 200
            assert "council_authorize" in list_resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_delivery_sink_closed_when_handler_registration_fails(
    monkeypatch, tmp_path, failure
) -> None:
    expected = failure("controlled route failure")

    def bad_handlers(*args, **kwargs):
        raise expected

    monkeypatch.setattr(mcp_app, "register_server_handlers", bad_handlers)
    sink = DeliverySink(str(tmp_path))
    with pytest.raises(failure) as caught:
        mcp_app.create_asgi_app(_write_catalog(tmp_path), host="127.0.0.1", delivery_sink=sink)
    assert caught.value is expected
    assert sink.closed.is_set() and not sink.thread.is_alive() and sink.file.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["factory", "middleware"])
async def test_delivery_sink_closed_before_lifespan_factory_failure(
    monkeypatch, tmp_path, where
) -> None:
    expected = RuntimeError("controlled app setup failure")
    created: list[DeliverySink | None] = []
    real_configured = delivery_trace.configured_sink

    def capture_sink():
        sink = real_configured()
        created.append(sink)
        return sink

    def fail(*args, **kwargs):
        raise expected

    target = "create_mcp_server" if where == "factory" else "BodySizeLimitMiddleware"
    monkeypatch.setattr(mcp_app, "configured_sink", capture_sink)
    monkeypatch.setattr(mcp_app, target, fail)
    monkeypatch.setenv("NOMOS_DELIVERY_TRACE", "1")
    monkeypatch.setenv("NOMOS_DELIVERY_TRACE_DIRECTORY", str(tmp_path))

    with pytest.raises(RuntimeError) as caught:
        mcp_app.create_asgi_app(_write_catalog(tmp_path), host="127.0.0.1")
    assert caught.value is expected
    assert len(created) == 1
    sink = created[0]
    assert sink is not None
    assert sink.closed.is_set() and not sink.thread.is_alive() and sink.file.closed
