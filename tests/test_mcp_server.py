# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit and lifecycle tests for the native Streamable-HTTP MCP server (nomos/mcp_server/)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx
import pytest
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, Field, ValidationError

from nomos.mcp_server import delivery_trace, security
from nomos.mcp_server import main as mcp_main
from nomos.mcp_server.app import create_asgi_app, create_mcp_server, resolve_config_file
from nomos.mcp_server.tools import TOOL_SPECS, list_tool_metadata
from nomos.service import registry as service_registry
from nomos.service.council_service import CouncilService
from nomos.service.schemas import CouncilManagementOutput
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
                "councils": {
                    "council-a": {},
                    "council-b": {},
                },
            }
        )
    )
    return str(path)


@asynccontextmanager
async def _run_asgi_lifespan(app):
    """Drive ASGI lifespan startup/shutdown around in-process httpx tests."""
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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 8), ("", 8), ("32", 32), (" 16 ", 16), ("0", 0), ("-4", 0), ("lots", 8)],
)
def test_workflow_max_concurrency_env_parsing(monkeypatch, raw, expected) -> None:
    if raw is None:
        monkeypatch.delenv(security.WORKFLOW_MAX_CONCURRENCY_ENV, raising=False)
    else:
        monkeypatch.setenv(security.WORKFLOW_MAX_CONCURRENCY_ENV, raw)
    assert security.workflow_max_concurrency() == expected


def test_install_credential_redaction_is_idempotent_and_redacts_secrets(caplog) -> None:
    security.install_credential_redaction()
    security.install_credential_redaction()

    expected_loggers = (
        "mcp",
        "mcp.server",
        "mcp.server.lowlevel",
        "mcp.server.lowlevel.server",
        "mcp.server.streamable_http",
        "mcp.server.streamable_http_manager",
        "starlette",
        "uvicorn",
        "uvicorn.error",
        "uvicorn.access",
        "nomos",
        "nomos.service",
        "nomos.mcp_server",
    )
    for name in expected_loggers:
        target = logging.getLogger(name)
        assert sum(isinstance(f, security.RedactCredentials) for f in target.filters) == 1

    target = logging.getLogger("mcp.server.lowlevel.server")
    with caplog.at_level(logging.ERROR, logger="mcp.server.lowlevel.server"):
        target.error(
            "Input failed: %s",
            {
                "auth_token": "CANARY-TOKEN",
                "agent_id": "agent-1",
                "env": {"API_KEY": "CANARY-ENV"},  # pragma: allowlist secret
            },
        )
    text = caplog.records[-1].getMessage()
    assert "CANARY" not in text
    assert "agent-1" in text


def test_redact_validation_error_strips_input_snippets() -> None:
    class SampleInput(BaseModel):
        auth_token: str = Field(max_length=8)
        management_token: str = Field(max_length=8)
        env: dict[str, str]

    with pytest.raises(ValidationError) as exc_info:
        SampleInput(
            auth_token="CANARY-AUTH-SECRET-LONG",
            management_token="CANARY-MGMT-SECRET-LONG",
            env={"SECRET_KEY": ["CANARY-ENV-VAL"]},
        )

    formatted = security.redact_validation_error(exc_info.value)
    assert "CANARY" not in formatted
    assert "input_value=" not in formatted
    assert "auth_token" in formatted
    assert "management_token" in formatted
    assert "env.SECRET_KEY" in formatted


def test_transport_security_settings_loopback_vs_wildcard() -> None:
    for host in ("127.0.0.1", "localhost", "::1"):
        cfg = security.build_transport_security_settings(host)
        assert cfg.enable_dns_rebinding_protection is True
        assert "127.0.0.1:*" in cfg.allowed_hosts
        assert "localhost:*" in cfg.allowed_hosts

    wildcard = security.build_transport_security_settings("0.0.0.0")  # noqa: S104
    assert wildcard.enable_dns_rebinding_protection is False
    assert wildcard.allowed_hosts == []

    explicit = security.build_transport_security_settings(
        "0.0.0.0",  # noqa: S104
        allowed_hosts=("council.internal:9901",),
        allowed_origins=("https://council.internal:9901",),
    )
    assert explicit.enable_dns_rebinding_protection is True
    assert explicit.allowed_hosts == ["council.internal:9901"]
    assert explicit.allowed_origins == ["https://council.internal:9901"]


@pytest.mark.asyncio
async def test_body_size_and_strict_json_middleware_composition() -> None:
    received_events: list[dict[str, Any]] = []
    sent_responses: list[dict[str, Any]] = []

    async def inner_app(scope, receive, send):
        first = await receive()
        received_events.append(first)
        second = await receive()
        received_events.append(second)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"ok":true}', "more_body": False})

    app = security.BodySizeLimitMiddleware(
        security.StrictJsonRpcMiddleware(inner_app),
        max_request_bytes=64,
        body_read_timeout_seconds=1.0,
    )

    async def collect_send(msg):
        sent_responses.append(msg)

    # 1. Upfront Content-Length > limit -> 413
    async def never_read():
        raise AssertionError("body should not be read when Content-Length exceeds limit")

    await app(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"content-length", b"128"), (b"content-type", b"application/json")],
        },
        never_read,
        collect_send,
    )
    assert sent_responses[0]["status"] == 413
    assert json.loads(sent_responses[1]["body"])["error"]["code"] == -32600

    # 2. Streaming body > limit -> 413
    sent_responses.clear()
    chunks = iter(
        [
            {"type": "http.request", "body": b"a" * 40, "more_body": True},
            {"type": "http.request", "body": b"b" * 40, "more_body": False},
        ]
    )

    async def stream_over():
        return next(chunks)

    await app(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"content-type", b"application/json")],
        },
        stream_over,
        collect_send,
    )
    assert sent_responses[0]["status"] == 413

    # 3. Slow body read -> 408
    sent_responses.clear()

    async def slow_receive():
        await anyio.sleep(5)
        return {"type": "http.request", "body": b"{}", "more_body": False}

    slow_app = security.BodySizeLimitMiddleware(
        inner_app, max_request_bytes=64, body_read_timeout_seconds=0.05
    )
    await slow_app(
        {"type": "http", "method": "POST", "path": "/mcp", "headers": []},
        slow_receive,
        collect_send,
    )
    assert sent_responses[0]["status"] == 408

    # 4. Duplicate JSON key -> 400 -32700 without echoing key names
    sent_responses.clear()
    dup_body = b'{"secret_key":"CANARY-1","secret_key":"CANARY-2"}'  # pragma: allowlist secret
    dup_msgs = iter([{"type": "http.request", "body": dup_body, "more_body": False}])
    await app(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"content-type", b"application/json; charset=utf-8")],
        },
        lambda: _async_next(dup_msgs),
        collect_send,
    )
    assert sent_responses[0]["status"] == 400
    err_body = sent_responses[1]["body"].decode("utf-8")
    assert "secret_key" not in err_body
    assert "CANARY" not in err_body
    assert json.loads(err_body)["error"]["code"] == -32700

    # 5. Valid body replays once and preserves subsequent http.disconnect
    sent_responses.clear()
    received_events.clear()
    valid_msgs = iter(
        [
            {"type": "http.request", "body": b'{"jsonrpc":"2.0"}', "more_body": False},
            {"type": "http.disconnect"},
        ]
    )
    await app(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"content-type", b"application/json")],
        },
        lambda: _async_next(valid_msgs),
        collect_send,
    )
    assert sent_responses[0]["status"] == 200
    assert received_events == [
        {"type": "http.request", "body": b'{"jsonrpc":"2.0"}', "more_body": False},
        {"type": "http.disconnect"},
    ]

    # 6. GET skips buffering completely
    sent_responses.clear()
    received_events.clear()
    get_msgs = iter([{"type": "http.disconnect"}, {"type": "http.disconnect"}])
    await app(
        {"type": "http", "method": "GET", "path": "/mcp", "headers": []},
        lambda: _async_next(get_msgs),
        collect_send,
    )
    assert received_events == [{"type": "http.disconnect"}, {"type": "http.disconnect"}]


async def _async_next(it):
    return next(it)


def test_delivery_sink_closes_on_startup_failure(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("NOMOS_DELIVERY_TRACE", "1")
    monkeypatch.setenv("NOMOS_DELIVERY_TRACE_DIRECTORY", str(tmp_path))

    created_sinks = []
    real_configured = delivery_trace.configured_sink

    def capture_sink():
        sink = real_configured()
        created_sinks.append(sink)
        return sink

    monkeypatch.setattr("nomos.mcp_server.app.configured_sink", capture_sink)

    def fail_register(*args, **kwargs):
        raise RuntimeError("boom during setup")

    monkeypatch.setattr("nomos.mcp_server.app.register_server_handlers", fail_register)

    with pytest.raises(RuntimeError, match="boom during setup"):
        create_asgi_app(config_file=str(tmp_path / "missing.yaml"))

    assert len(created_sinks) == 1
    sink = created_sinks[0]
    assert sink is not None
    assert sink.closed.is_set()
    assert not sink.thread.is_alive()
    assert sink.file.closed


def test_tool_specs_and_metadata_count_and_schemas() -> None:
    tools = list_tool_metadata()
    assert len(TOOL_SPECS) == 19
    assert len(tools) == 19
    assert all(spec.is_workflow for spec in TOOL_SPECS)
    # Static metadata is cached lazily across repeated list_tools() / debug calls.
    tools_again = list_tool_metadata()
    assert tools_again == tools
    assert tools_again[0] is tools[0]
    by_name = {tool.name: tool for tool in tools}
    auth_schema = by_name["council_authorize"].inputSchema
    assert "oneOf" not in auth_schema
    assert set(auth_schema.keys()) == {"$defs", "properties", "required", "title", "type"}
    for tool in tools:
        assert tool.outputSchema == {
            "type": "object",
            "properties": {"result": {"type": "string", "title": "Result"}},
            "required": ["result"],
            "title": "_WrappedResult",
        }


@pytest.mark.asyncio
async def test_mcp_server_routes_stateless_wire_and_error_parity(
    monkeypatch, tmp_path, caplog
) -> None:
    monkeypatch.setattr(CouncilService, "init_stores", init_test_account)
    monkeypatch.setattr(service_registry, "_registries", {})
    monkeypatch.delenv("NOMOS_DELIVERY_TRACE", raising=False)
    caplog.set_level(logging.DEBUG)

    catalog = _write_catalog(tmp_path)
    app = create_asgi_app(catalog, host="127.0.0.1", port=9901, server_name="Nomos Test")

    async with _run_asgi_lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:9901", headers=MCP_ACCOUNT_HEADERS
        ) as http:
            health = await http.get("/healthz")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}

            tools_resp = await http.get("/debug/tools/list")
            assert tools_resp.status_code == 200
            payload = tools_resp.json()
            assert payload["count"] == len(TOOL_SPECS)
            assert payload["server_name"] == "Nomos Test"
            assert all("schema" not in item for item in payload["tools"])

            one_tool = await http.get("/debug/tools/list", params={"name": "council_authorize"})
            assert one_tool.status_code == 200
            tool_schema = one_tool.json()["tools"][0]["schema"]
            assert "oneOf" not in tool_schema
            assert set(tool_schema.keys()) == {"$defs", "properties", "required", "title", "type"}

            missing_tool = await http.get("/debug/tools/list", params={"name": "nope"})
            assert missing_tool.status_code == 404

            # Old NAT /debug/tools/call/* endpoint must not exist.
            call_debug = await http.post("/debug/tools/call/council_list_councils", json={})
            assert call_debug.status_code == 404

            # Verify stateless SSE response and absence of mcp-session-id on raw POST /mcp.
            raw_init = await http.post(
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
                        "clientInfo": {"name": "test-client", "version": "1.0"},
                    },
                },
            )
            assert raw_init.status_code == 200
            assert raw_init.headers["content-type"].startswith("text/event-stream")
            assert "mcp-session-id" not in {k.lower() for k in raw_init.headers}

            # End-to-end MCP ClientSession checks.
            async with (
                streamable_http_client("http://127.0.0.1:9901/mcp", http_client=http) as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                listed = await session.list_tools()
                assert len(listed.tools) == 19

                # Empty query argument on council_get_public_key passes cleanly.
                pub = await session.call_tool("council_get_public_key", {"query": ""})
                assert not pub.isError
                assert pub.structuredContent == {"result": pub.content[0].text}

                # v1 unknown council -> isError=True, no structuredContent, no leaked secrets.
                err = await session.call_tool(
                    "council_authorize",
                    {
                        "auth_token": "CANARY-AUTH",
                        "agent_id": "agent-dev",
                        "council_id": "no-such-council",
                        "command": "ls",
                        "working_directory": "/srv",
                        "env": {"API_KEY": "CANARY-ENV"},  # pragma: allowlist secret
                    },
                )
                assert err.isError
                assert not err.structuredContent
                assert "Unknown council_id" in err.content[0].text
                assert "CANARY" not in err.content[0].text

                # v2 unknown council -> isError=False with serialized JSON error.
                # Also verifies omitted api_version is promoted to v2 for tool_call.
                err_v2 = await session.call_tool(
                    "council_v2_authorize",
                    {
                        "auth_token": "CANARY-AUTH",
                        "agent_id": "agent-dev",
                        "council_id": "no-such-council",
                        "tool_call": {
                            "tool_name": "read_file",
                            "subject": "/tmp/a",
                            "arguments": {"path": "/tmp/a"},
                        },
                    },
                )
                assert not err_v2.isError
                assert err_v2.structuredContent == {"result": err_v2.content[0].text}
                err_v2_json = json.loads(err_v2.content[0].text)
                assert err_v2_json["status"] == "error"
                assert "Unknown council_id" in err_v2_json["error"]

                # ValidationError omits input_value secrets and structuredContent.
                bad = await session.call_tool(
                    "council_authorize",
                    {
                        "auth_token": "CANARY-VAL-AUTH",
                        "agent_id": "agent-dev",
                        "command": "",
                        "working_directory": "",
                        "env": {"SECRET": "CANARY-VAL-ENV"},  # pragma: allowlist secret
                    },
                )
                assert bad.isError
                assert not bad.structuredContent
                assert "CANARY" not in bad.content[0].text

                # Duplicate JSON member on POST /mcp -> 400 JSON-RPC -32700 without echoing keys.
                dup_resp = await http.post(
                    "/mcp",
                    headers={
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json",
                    },
                    content=b'{"jsonrpc":"2.0","id":9,"method":"tools/list","method":"tools/list"}',
                )
                assert dup_resp.status_code == 400
                dup_json = dup_resp.json()
                assert dup_json["error"]["code"] == -32700
                assert "tools/list" not in dup_json["error"]["message"]

                # Management tool works cleanly.
                councils = await session.call_tool("council_list_councils", {})
                assert not councils.isError
                assert json.loads(councils.content[0].text)["success"] is False
                monkeypatch.setenv("COUNCIL_MANAGEMENT_TOKEN", "fixture-management")
                councils = await session.call_tool(
                    "council_list_councils", {"management_token": "fixture-management"}
                )
                councils_data = json.loads(councils.content[0].text)
                assert councils_data["success"] is True
                assert councils_data["default_council_id"] == "council-a"

    logged = "\n".join(
        rec.getMessage() for rec in caplog.records if not rec.name.startswith("mcp.client")
    )
    assert "CANARY" not in logged


@pytest.mark.asyncio
async def test_per_tool_concurrency_cap_and_lifespan_owner_drain(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(CouncilService, "init_stores", init_test_account)
    monkeypatch.setattr(service_registry, "_registries", {})
    catalog = _write_catalog(tmp_path)

    active = 0
    max_active = 0

    def blocking_list(self, input_data):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            time.sleep(0.05)
            return CouncilManagementOutput(success=True, default_council_id="council-a")
        finally:
            active -= 1

    monkeypatch.setattr(
        "nomos.service.management.CatalogManagementService.list_councils", blocking_list
    )

    app = create_asgi_app(catalog, host="127.0.0.1", max_concurrency=2)
    async with _run_asgi_lifespan(app):
        reg = await service_registry.get_registry(catalog)
        assert reg._owners == 1
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:9901", headers=MCP_ACCOUNT_HEADERS
        ) as http:
            async with (
                streamable_http_client("http://127.0.0.1:9901/mcp", http_client=http) as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                results = await asyncio.gather(
                    *(session.call_tool("council_list_councils", {}) for _ in range(5))
                )
        assert len(results) == 5
        assert all(not r.isError for r in results)
        assert max_active <= 2

    # Lifespan exit must have released and closed the registry.
    assert reg._closed is True


def test_resolve_config_file_and_cli_main_wires_uvicorn(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("COUNCIL_CATALOG_PATH", "/tmp/from-env.yaml")
    assert resolve_config_file() == "/tmp/from-env.yaml"
    assert resolve_config_file("/tmp/explicit.yaml") == "/tmp/explicit.yaml"

    catalog = _write_catalog(tmp_path)
    captured: dict[str, Any] = {}

    class FakeServer:
        def __init__(self, config):
            captured["config"] = config

        def run(self):
            captured["ran"] = True

    monkeypatch.setattr(mcp_main.uvicorn, "Server", FakeServer)
    server, manager = create_mcp_server(catalog, host="127.0.0.1", server_name="CLI Test")
    assert server.name == "CLI Test"
    assert manager.stateless is True
    assert manager.json_response is False

    rc = mcp_main.main(
        [
            "--config",
            catalog,
            "--host",
            "127.0.0.1",
            "--port",
            "9915",
            "--server-name",
            "CLI Council",
            "--enable-debate",
            "--max-debate-rounds",
            "2",
            "--max-concurrency",
            "4",
        ]
    )
    assert rc == 0
    assert captured["ran"] is True
    cfg = captured["config"]
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 9915
    assert cfg.server_header is False
    assert cfg.loop == "auto"
    assert cfg.http == "auto"


def test_child_logger_redaction_clears_secrets_and_tracebacks(caplog) -> None:
    security.install_credential_redaction()
    with caplog.at_level(logging.WARNING):
        for name in ("nomos.mcp_server.tools", "nomos.service.council_service"):
            try:
                raise RuntimeError("boom auth_token=CANARY-TRACEBACK")
            except RuntimeError:
                logging.getLogger(name).exception(
                    "Failed call auth_token=CANARY-CHILD-SECRET"  # pragma: allowlist secret
                )
    assert "CANARY-CHILD-SECRET" not in caplog.text
    assert "CANARY-TRACEBACK" not in caplog.text
    for rec in caplog.records:
        if rec.name in {"nomos.mcp_server.tools", "nomos.service.council_service"}:
            assert rec.exc_info is None


def test_resolve_tls_fails_closed_on_partial_listener_env(monkeypatch) -> None:
    from nomos.mcp_server import main as mcp_main
    from nomos_runtime import TLSConfigurationError

    monkeypatch.delenv("COUNCIL_LISTENER_TLS_ENABLED", raising=False)
    monkeypatch.setenv("COUNCIL_LISTENER_TLS_CERT_FILE", "/tmp/cert.pem")
    with pytest.raises(TLSConfigurationError):
        mcp_main._resolve_tls("")


def test_create_mcp_server_forwards_max_request_body_size(tmp_path) -> None:
    import inspect

    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    catalog = _write_catalog(tmp_path)
    _, manager = create_mcp_server(catalog, host="127.0.0.1", max_request_bytes=123456)
    if (
        "max_request_body_size"
        in inspect.signature(StreamableHTTPSessionManager.__init__).parameters
    ):
        assert manager.max_request_body_size == 123456  # type: ignore[attr-defined]


def test_alpha_strict_listener_enforcement_on_non_loopback_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from nomos_runtime import TLSConfigurationError

    alpha_catalog = tmp_path / "alpha-catalog.yaml"
    alpha_catalog.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "server": {"host": "127.0.0.1", "port": 9901},
                "shared": {
                    "require_auth": False,
                    "require_council_membership": True,
                    "llm_backends": {},
                    "members": [],
                    "opa": {"enabled": False},
                    "council_key_path": "",
                    "ledger_path": "",
                    "storage": {"mode": "redis"},
                    "redis": {
                        "host": "redis.internal",
                        "password": "alpha-strong-redis-password",  # pragma: allowlist secret
                        "account_integrity_key": (
                            "alpha-strong-integrity-key"  # pragma: allowlist secret
                        ),
                    },
                },
                "councils": {"council-a": {}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
    for suffix in mcp_main._TLS_ENV_SUFFIXES:
        monkeypatch.delenv(f"COUNCIL_LISTENER{suffix}", raising=False)

    # Loopback behind mTLS sidecar stays allowed without listener TLS.
    assert mcp_main._resolve_tls("", host="127.0.0.1") is None

    # Direct non-loopback listener without TLS must fail closed in Alpha.
    with pytest.raises(TLSConfigurationError, match="verified client certificates"):
        mcp_main._resolve_tls("", host="0.0.0.0")  # noqa: S104

    with pytest.raises(TLSConfigurationError, match="verified client certificates"):
        mcp_main.main(["--config", str(alpha_catalog), "--host", "0.0.0.0"])  # noqa: S104


def test_transport_security_rejects_origin_only_allowlist_on_wildcard(tmp_path) -> None:
    catalog = _write_catalog(tmp_path)
    with pytest.raises(ValueError, match="allowed_origins requires non-empty allowed_hosts"):
        security.build_transport_security_settings(
            "0.0.0.0",  # noqa: S104
            allowed_origins=("https://allowed.example",),
        )

    with pytest.raises(ValueError, match="allowed_origins requires non-empty allowed_hosts"):
        create_asgi_app(
            catalog,
            host="0.0.0.0",  # noqa: S104
            allowed_origins=("https://allowed.example",),
        )

    loopback = security.build_transport_security_settings(
        "127.0.0.1",
        allowed_origins=("https://allowed.example",),
    )
    assert loopback.enable_dns_rebinding_protection is True
    assert loopback.allowed_origins == ["https://allowed.example"]


def test_iter_sse_json_events_preserves_unicode_line_separators() -> None:
    from nomos_runtime.mcp_http import extract_jsonrpc_result, iter_sse_json_events

    text_with_seps = "before\u2028middle\u2029next\u0085after"
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "result": {"content": [{"type": "text", "text": text_with_seps}]},
        },
        ensure_ascii=False,
    )
    body = f"event: message\r\ndata: {payload}\r\n\r\ndata: [DONE]\r".encode()
    events = iter_sse_json_events(body)
    assert len(events) == 1
    assert events[0]["result"]["content"][0]["text"] == text_with_seps

    extracted = extract_jsonrpc_result(body, "text/event-stream", request_id=7)
    assert extracted["content"][0]["text"] == text_with_seps
