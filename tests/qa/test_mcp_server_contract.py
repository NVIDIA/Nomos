# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Blind specification-driven adversarial QA contract suite for ``nomos.mcp_server``."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import yaml
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import ValidationError

from nomos.service.council_service import CouncilService, request_agent_token
from nomos.service.registry import CouncilRegistry
from nomos.service.schemas import AuthorizeInput, AuthorizeOutput
from tests.fixtures.mcp_account import MCP_ACCOUNT_HEADERS, init_test_account


@pytest.fixture(autouse=True)
def _stub_council_init_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use a fixture account instead of an external Redis account store."""
    monkeypatch.setattr(CouncilService, "init_stores", init_test_account)


WILDCARD_HOST = "0.0.0.0"  # noqa: S104

EXPECTED_TOOLS = frozenset(
    {
        "council_propose_intent",
        "council_v1_propose_intent",
        "council_v2_propose_intent",
        "council_authorize",
        "council_v1_authorize",
        "council_v2_authorize",
        "council_check_status",
        "council_pending_approvals",
        "council_get_public_key",
        "council_ledger_page",
        "council_ledger_get",
        "council_check_writ_status",
        "council_list_councils",
        "council_show_council",
        "council_runtime_readiness",
        "council_create_council",
        "council_put_council_profile",
        "council_set_council_enabled",
        "council_validate_catalog",
    }
)

MCP_HEADERS = {
    **MCP_ACCOUNT_HEADERS,
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-03-26",
}


def _write_multi_council_catalog(tmp_path: Path, *, host: str = "127.0.0.1") -> Path:
    """Create a temporary multi-council YAML catalog with auth/OPA/telemetry disabled."""
    alpha_keys = tmp_path / "keys-alpha"
    beta_keys = tmp_path / "keys-beta"
    alpha_keys.mkdir(parents=True, exist_ok=True)
    beta_keys.mkdir(parents=True, exist_ok=True)

    catalog = {
        "default_council_id": "council-alpha",
        "server": {
            "host": host,
            "port": 9901,
            "transport": "streamable-http",
            "server_name": "Nomos Council QA",
        },
        "shared": {
            "require_auth": False,
            "require_council_membership": False,
            "opa": {"enabled": False},
            "system_one": {"enabled": False},
            "telemetry": {"enabled": False, "redis_enabled": False},
            "redis": {"host": ""},
            "storage": {"mode": "redis"},
            "llm_backends": {
                "qa-llm": {
                    "provider": "openai",
                    "model": "gpt-4o-mini",
                    "api_key": "sk-qa-dummy-not-a-secret",  # pragma: allowlist secret
                }
            },
            "members": [
                {
                    "id": "qa-reviewer",
                    "backend": "qa-llm",
                    "priorities": ["Verify command safety and blast radius"],
                }
            ],
        },
        "councils": {
            "council-alpha": {
                "council_key_path": str(alpha_keys),
            },
            "council-beta": {
                "council_key_path": str(beta_keys),
            },
        },
    }
    catalog_path = tmp_path / "council_catalog.yaml"
    catalog_path.write_text(yaml.safe_dump(catalog), encoding="utf-8")
    return catalog_path


@asynccontextmanager
async def _run_asgi_lifespan(app: Any) -> AsyncIterator[None]:
    """Drive the ASGI lifespan protocol (startup -> yield -> shutdown)."""
    startup_done = anyio.Event()
    shutdown_done = anyio.Event()
    shutdown_trigger = anyio.Event()
    startup_acked = False
    shutdown_acked = False
    lifespan_error: BaseException | None = None
    in_flight_messages: list[dict[str, Any]] = [{"type": "lifespan.startup"}]

    async def receive() -> dict[str, Any]:
        if in_flight_messages:
            return in_flight_messages.pop(0)
        await shutdown_trigger.wait()
        return {"type": "lifespan.shutdown"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal lifespan_error, startup_acked, shutdown_acked
        msg_type = message["type"]
        if msg_type == "lifespan.startup.complete":
            startup_acked = True
            startup_done.set()
        elif msg_type == "lifespan.startup.failed":
            startup_acked = True
            lifespan_error = RuntimeError(message.get("message", "ASGI lifespan startup failed"))
            startup_done.set()
        elif msg_type == "lifespan.shutdown.complete":
            shutdown_acked = True
            shutdown_done.set()
        elif msg_type == "lifespan.shutdown.failed":
            shutdown_acked = True
            lifespan_error = RuntimeError(message.get("message", "ASGI lifespan shutdown failed"))
            shutdown_done.set()

    async def _run() -> None:
        nonlocal lifespan_error
        try:
            await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
        except BaseException as exc:
            lifespan_error = exc
        finally:
            if lifespan_error is None:
                if not startup_acked:
                    lifespan_error = RuntimeError(
                        "ASGI lifespan exited before startup acknowledgement"
                    )
                elif not shutdown_acked:
                    lifespan_error = RuntimeError(
                        "ASGI lifespan exited before shutdown acknowledgement"
                    )
            startup_done.set()
            shutdown_done.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run)
        with anyio.fail_after(5.0):
            await startup_done.wait()
        if lifespan_error is not None:
            raise lifespan_error
        try:
            yield
        finally:
            shutdown_trigger.set()
            with anyio.fail_after(5.0):
                await shutdown_done.wait()
            if lifespan_error is not None:
                raise lifespan_error


@asynccontextmanager
async def _open_mcp_session(
    app: Any,
    *,
    base_url: str = "http://127.0.0.1:9901",
    headers: dict[str, str] | None = None,
) -> AsyncIterator[tuple[ClientSession, Any]]:
    """Open an initialized MCP ClientSession over httpx.ASGITransport."""
    transport = httpx.ASGITransport(app=app)
    async with _run_asgi_lifespan(app):
        async with httpx.AsyncClient(
            transport=transport,
            base_url=base_url,
            headers={**MCP_ACCOUNT_HEADERS, **(headers or {})},
        ) as http_client:
            async with streamable_http_client(
                f"{base_url}/mcp",
                http_client=http_client,
            ) as (read_stream, write_stream, get_session_id):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    yield session, get_session_id


def _parse_sse_json_messages(raw_text: str) -> list[dict[str, Any]]:
    """Extract JSON-RPC objects from SSE ``data:`` events."""
    events: list[dict[str, Any]] = []
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[len("data:") :].lstrip())
        elif line == "" and data_lines:
            events.append(json.loads("\n".join(data_lines)))
            data_lines.clear()
    if data_lines:
        events.append(json.loads("\n".join(data_lines)))
    return events


async def _call_raw_asgi_http(
    app: Any,
    *,
    method: str,
    path: str,
    headers: list[tuple[bytes, bytes]],
    receive: Any,
) -> tuple[int, dict[str, str], bytes]:
    """Invoke an ASGI HTTP app directly and capture status, headers, and body bytes."""
    status_code = 500
    response_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, response_headers
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            response_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in message.get("headers", [])
            }
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 9901),
    }
    await app(scope, receive, send)
    return status_code, response_headers, b"".join(chunks)


def _assert_output_schema_wrapped_result(output_schema: Any) -> None:
    """Assert NAT 1.9.0 / FastMCP outputSchema parity: ``{"result": <string>}``."""
    assert isinstance(output_schema, dict)
    assert output_schema.get("type") == "object"
    properties = output_schema.get("properties")
    assert isinstance(properties, dict)
    assert "result" in properties
    assert properties["result"].get("type") == "string"
    required = output_schema.get("required")
    assert isinstance(required, list)
    assert "result" in required


def _assert_success_json_and_structured_content(result: Any) -> dict[str, Any]:
    """Assert ``isError=False``, JSON text content, and ``structuredContent={"result": text}``."""
    assert result.isError is False
    assert len(result.content) == 1
    text = result.content[0].text
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    assert result.structuredContent == {"result": text}
    return parsed


# ---------------------------------------------------------------------------
# 1. 18-Tool Catalog & Schema Parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_tools_returns_all_18_tools_with_output_schema(tmp_path: Path) -> None:
    from nomos.mcp_server.app import create_asgi_app, create_mcp_server

    assert callable(create_mcp_server)
    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    async with _open_mcp_session(app) as (session, _):
        listed = await session.list_tools()

    assert len(listed.tools) == len(EXPECTED_TOOLS)
    assert {tool.name for tool in listed.tools} == EXPECTED_TOOLS
    for tool in listed.tools:
        assert isinstance(tool.description, str) and tool.description.strip()
        assert isinstance(tool.inputSchema, dict)
        assert tool.inputSchema.get("type") == "object"
        _assert_output_schema_wrapped_result(tool.outputSchema)


@pytest.mark.asyncio
async def test_authorize_input_schema_matches_legacy_flat_contract(tmp_path: Path) -> None:
    from nomos.mcp_server.app import create_asgi_app

    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    async with _open_mcp_session(app) as (session, _):
        listed = await session.list_tools()

    by_name = {tool.name: tool for tool in listed.tools}
    for tool_name in ("council_authorize", "council_v1_authorize", "council_v2_authorize"):
        schema = by_name[tool_name].inputSchema
        props = schema.get("properties", {})
        for key in (
            "api_version",
            "auth_token",
            "agent_id",
            "council_id",
            "policy_only",
            "command",
            "working_directory",
            "tool_call",
            "env",
            "rollback_plan",
        ):
            assert key in props, f"{tool_name} missing flat top-level property {key!r}"
        assert props["policy_only"]["type"] == "boolean"
        assert props["policy_only"]["default"] is False
        assert "input" not in props
        assert "oneOf" not in schema
        assert set(schema.keys()) == {"$defs", "properties", "required", "title", "type"}


@pytest.mark.asyncio
async def test_policy_only_mcp_call_requires_auth_even_in_development(tmp_path: Path) -> None:
    from nomos.mcp_server.app import create_asgi_app

    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    async with _run_asgi_lifespan(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9901"
        ) as http:
            response = await http.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "council_authorize",
                        "arguments": {"policy_only": True},
                    },
                },
            )

    assert response.status_code == 401
    assert not response.content


@pytest.mark.asyncio
async def test_authorize_tool_call_with_omitted_api_version_infers_v2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nomos.mcp_server.app import create_asgi_app

    tool_call_payload = {
        "tool_name": "read_file",
        "arguments": {"path": "/tmp/demo.txt"},
        "subject": "/tmp/demo.txt",
    }
    parsed_model = AuthorizeInput.model_validate(
        {
            "agent_id": "agent-1",
            "tool_call": tool_call_payload,
        }
    )
    assert parsed_model.api_version == "v2"

    # Server-side domain validation still enforces command-vs-tool_call exclusivity.
    with pytest.raises(ValidationError):
        AuthorizeInput.model_validate(
            {
                "agent_id": "agent-1",
                "command": "ls -la",
                "working_directory": "/tmp",
                "tool_call": tool_call_payload,
            }
        )

    captured_inputs: list[AuthorizeInput] = []

    async def stub_authorize(
        self: CouncilService,
        input_data: AuthorizeInput,
        enable_debate: bool = False,
        max_debate_rounds: int = 1,
    ) -> AuthorizeOutput:
        captured_inputs.append(input_data)
        return AuthorizeOutput(
            api_version=input_data.api_version,
            council_id=input_data.council_id,
            status="denied",
            error="stubbed for contract check",
        )

    monkeypatch.setattr(CouncilService, "authorize", stub_authorize)

    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    async with _open_mcp_session(app) as (session, _):
        # Omitted api_version with structured tool_call on a known council must
        # forward api_version == "v2" across the service boundary.
        res_known = await session.call_tool(
            "council_authorize",
            {
                "agent_id": "agent-1",
                "council_id": "council-alpha",
                "tool_call": tool_call_payload,
            },
        )
        known_payload = _assert_success_json_and_structured_content(res_known)
        assert known_payload["api_version"] == "v2"
        assert known_payload["council_id"] == "council-alpha"
        assert len(captured_inputs) == 1
        assert captured_inputs[0].api_version == "v2"
        assert captured_inputs[0].council_id == "council-alpha"

        # Omitted api_version with structured tool_call must infer v2 in AuthorizeInput
        # and reach council lookup.
        res_default = await session.call_tool(
            "council_authorize",
            {
                "agent_id": "agent-1",
                "council_id": "missing-council",
                "tool_call": tool_call_payload,
            },
        )
        assert res_default.isError is True
        assert not res_default.structuredContent
        err_text = res_default.content[0].text
        assert "missing-council" in err_text
        assert "oneOf" not in err_text

        res_v2 = await session.call_tool(
            "council_v2_authorize",
            {
                "api_version": "",
                "agent_id": "agent-1",
                "council_id": "missing-council",
                "tool_call": tool_call_payload,
            },
        )
        payload = _assert_success_json_and_structured_content(res_v2)
        assert payload["status"] == "error"
        assert "missing-council" in payload["error"]

        res_ambiguous = await session.call_tool(
            "council_authorize",
            {
                "agent_id": "agent-1",
                "council_id": "council-alpha",
                "command": "ls -la",
                "working_directory": "/tmp",
                "tool_call": tool_call_payload,
            },
        )
        assert res_ambiguous.isError is True
        assert not res_ambiguous.structuredContent


@pytest.mark.asyncio
async def test_council_get_public_key_accepts_query_and_empty_dict(tmp_path: Path) -> None:
    from nomos.mcp_server.app import create_asgi_app

    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    async with _open_mcp_session(app) as (session, _):
        res_empty = await session.call_tool("council_get_public_key", {})
        res_query = await session.call_tool("council_get_public_key", {"query": ""})

    payload_empty = _assert_success_json_and_structured_content(res_empty)
    payload_query = _assert_success_json_and_structured_content(res_query)
    assert payload_empty["error"] == ""
    assert payload_query["error"] == ""
    assert len(payload_empty["public_key_hex"]) == 64
    assert payload_query["public_key_hex"] == payload_empty["public_key_hex"]


# ---------------------------------------------------------------------------
# 2. Stateless HTTP + SSE Wire Contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stateless_http_sse_wire_contract_no_session_id(tmp_path: Path, monkeypatch) -> None:
    from nomos.mcp_server.app import create_asgi_app

    monkeypatch.setenv("COUNCIL_MANAGEMENT_TOKEN", "fixture-management")
    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    transport = httpx.ASGITransport(app=app)
    async with _run_asgi_lifespan(app):
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:9901",
        ) as client:
            init_resp = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "qa-probe", "version": "1.0"},
                    },
                },
            )
            assert init_resp.status_code == 200
            assert "text/event-stream" in init_resp.headers.get("content-type", "")
            assert "mcp-session-id" not in {k.lower() for k in init_resp.headers}
            init_frames = _parse_sse_json_messages(init_resp.text)
            assert init_frames and "result" in init_frames[0]

            notif_resp = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            assert notif_resp.status_code == 202
            assert "mcp-session-id" not in {k.lower() for k in notif_resp.headers}

            call_resp = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "council_list_councils",
                        "arguments": {"management_token": "fixture-management"},
                    },
                },
            )
            assert call_resp.status_code == 200
            assert "text/event-stream" in call_resp.headers.get("content-type", "")
            assert "mcp-session-id" not in {k.lower() for k in call_resp.headers}
            call_frames = _parse_sse_json_messages(call_resp.text)
            assert call_frames
            result_obj = call_frames[0]["result"]
            assert result_obj.get("isError") is False
            text = result_obj["content"][0]["text"]
            parsed = json.loads(text)
            assert isinstance(parsed, dict)
            assert parsed["success"] is True
            assert result_obj.get("structuredContent") == {"result": text}

    async with _open_mcp_session(app) as (_, get_session_id):
        assert get_session_id() is None


# ---------------------------------------------------------------------------
# 3. Compatibility & Explicit HTTP Surface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_healthz_and_debug_tools_list_and_retired_routes(tmp_path: Path) -> None:
    from nomos.mcp_server.app import create_asgi_app

    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    transport = httpx.ASGITransport(app=app)
    async with _run_asgi_lifespan(app):
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:9901",
        ) as client:
            healthz = await client.get("/healthz")
            assert healthz.status_code == 200

            list_resp = await client.get("/debug/tools/list")
            assert list_resp.status_code == 200
            list_data = list_resp.json()
            assert list_data["count"] == len(EXPECTED_TOOLS)
            assert isinstance(list_data["server_name"], str) and list_data["server_name"]
            assert len(list_data["tools"]) == len(EXPECTED_TOOLS)
            for item in list_data["tools"]:
                assert {"name", "description", "is_workflow"} <= set(item.keys())
                assert "schema" not in item
            assert {item["name"] for item in list_data["tools"]} == EXPECTED_TOOLS

            named_resp = await client.get("/debug/tools/list", params={"name": "council_authorize"})
            assert named_resp.status_code == 200
            named_data = named_resp.json()
            tool_schema = named_data.get("schema") or (
                named_data["tools"][0].get("schema") if named_data.get("tools") else None
            )
            assert isinstance(tool_schema, dict)
            assert "properties" in tool_schema
            assert "oneOf" not in tool_schema
            assert set(tool_schema.keys()) == {"$defs", "properties", "required", "title", "type"}

            missing_resp = await client.get("/debug/tools/list", params={"name": "no_such_tool"})
            assert missing_resp.status_code == 404

            call_auth = await client.post("/debug/tools/call/council_authorize", json={})
            assert call_auth.status_code == 404

            call_list = await client.post("/debug/tools/call/council_list_councils", json={})
            assert call_list.status_code == 404

            mem_stats = await client.get("/debug/memory/stats")
            assert mem_stats.status_code == 404


# ---------------------------------------------------------------------------
# 4. Error Semantics Parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v2_and_management_tools_return_is_error_false_with_structured_content(
    tmp_path: Path, monkeypatch
) -> None:
    from nomos.mcp_server.app import create_asgi_app

    monkeypatch.setenv("COUNCIL_MANAGEMENT_TOKEN", "fixture-management")
    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    async with _open_mcp_session(app) as (session, _):
        v2_auth = await session.call_tool(
            "council_v2_authorize",
            {
                "api_version": "v2",
                "agent_id": "agent-1",
                "council_id": "unknown-council",
                "command": "ls -la",
                "working_directory": "/tmp",
            },
        )
        v2_auth_payload = _assert_success_json_and_structured_content(v2_auth)
        assert v2_auth_payload["status"] == "error"
        assert "unknown-council" in v2_auth_payload["error"]

        v2_prop = await session.call_tool(
            "council_v2_propose_intent",
            {
                "api_version": "v2",
                "agent_id": "agent-1",
                "council_id": "unknown-council",
                "description": "Inspect pods in staging namespace",
                "target_resource": "k8s/staging",
            },
        )
        v2_prop_payload = _assert_success_json_and_structured_content(v2_prop)
        assert v2_prop_payload["success"] is False
        assert "unknown-council" in v2_prop_payload["error"]

        councils_res = await session.call_tool(
            "council_list_councils", {"management_token": "fixture-management"}
        )
        councils_payload = _assert_success_json_and_structured_content(councils_res)
        assert councils_payload["success"] is True
        council_ids = {entry["council_id"] for entry in councils_payload["councils"]}
        assert {"council-alpha", "council-beta"} <= council_ids


@pytest.mark.asyncio
async def test_v1_and_default_tools_return_is_error_true_without_structured_content(
    tmp_path: Path,
) -> None:
    from nomos.mcp_server.app import create_asgi_app

    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    cases: list[tuple[str, dict[str, Any]]] = [
        (
            "council_authorize",
            {
                "agent_id": "agent-1",
                "council_id": "unknown-council",
                "command": "ls -la",
                "working_directory": "/tmp",
            },
        ),
        (
            "council_v1_authorize",
            {
                "agent_id": "agent-1",
                "council_id": "unknown-council",
                "command": "ls -la",
                "working_directory": "/tmp",
            },
        ),
        (
            "council_propose_intent",
            {
                "agent_id": "agent-1",
                "council_id": "unknown-council",
                "description": "Inspect pods in staging namespace",
                "target_resource": "k8s/staging",
            },
        ),
        (
            "council_v1_propose_intent",
            {
                "agent_id": "agent-1",
                "council_id": "unknown-council",
                "description": "Inspect pods in staging namespace",
                "target_resource": "k8s/staging",
            },
        ),
        (
            "council_check_status",
            {"intent_id": "intent-123", "council_id": "unknown-council"},
        ),
        (
            "council_check_writ_status",
            {"writ_id": "writ-123", "council_id": "unknown-council"},
        ),
    ]

    async with _open_mcp_session(app) as (session, _):
        for tool_name, arguments in cases:
            res = await session.call_tool(tool_name, arguments)
            assert res.isError is True, f"{tool_name} must fail with isError=True"
            assert not res.structuredContent, f"{tool_name} must omit structuredContent on error"
            assert res.content and res.content[0].text


# ---------------------------------------------------------------------------
# 5. Security Boundary Middleware
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_strict_json_rpc_rejects_duplicate_keys_without_key_echo(tmp_path: Path) -> None:
    from nomos.mcp_server.app import create_asgi_app

    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    top_level_dup = b'{"jsonrpc":"2.0","id":1,"id":2,"method":"tools/list"}'
    nested_dup = (
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"council_get_public_key",'
        b'"arguments":{"canary_duplicate_member":1,"canary_duplicate_member":2}}}'
    )

    transport = httpx.ASGITransport(app=app)
    async with _run_asgi_lifespan(app):
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:9901",
        ) as client:
            for raw_body in (top_level_dup, nested_dup):
                resp = await client.post("/mcp", headers=MCP_HEADERS, content=raw_body)
                assert resp.status_code == 400
                body = resp.json()
                assert body.get("jsonrpc") == "2.0"
                assert "error" in body and "message" in body["error"]
                assert "canary_duplicate_member" not in resp.text


@pytest.mark.asyncio
async def test_strict_json_rpc_middleware_does_not_buffer_get_delete_and_replays_disconnect() -> (
    None
):
    from nomos.mcp_server.security import StrictJsonRpcMiddleware

    recorded_methods: list[str] = []
    replayed_events: list[dict[str, Any]] = []
    get_receive_called = False

    async def inner_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        recorded_methods.append(scope["method"])
        if scope["method"] == "POST":
            replayed_events.append(await receive())
            replayed_events.append(await receive())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = StrictJsonRpcMiddleware(inner_app)

    async def unbuffered_receive() -> dict[str, Any]:
        nonlocal get_receive_called
        get_receive_called = True
        return {"type": "http.disconnect"}

    for method in ("GET", "DELETE"):
        get_receive_called = False
        status, _, _ = await _call_raw_asgi_http(
            middleware,
            method=method,
            path="/mcp",
            headers=[(b"host", b"127.0.0.1:9901")],
            receive=unbuffered_receive,
        )
        assert status == 200
        assert get_receive_called is False

    incoming = [
        {
            "type": "http.request",
            "body": b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            "more_body": False,
        },
        {"type": "http.disconnect"},
    ]

    async def post_receive() -> dict[str, Any]:
        return incoming.pop(0)

    status, _, _ = await _call_raw_asgi_http(
        middleware,
        method="POST",
        path="/mcp",
        headers=[(b"host", b"127.0.0.1:9901"), (b"content-type", b"application/json")],
        receive=post_receive,
    )
    assert status == 200
    assert recorded_methods == ["GET", "DELETE", "POST"]
    assert replayed_events == [
        {
            "type": "http.request",
            "body": b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            "more_body": False,
        },
        {"type": "http.disconnect"},
    ]


@pytest.mark.asyncio
async def test_body_size_limit_middleware_rejects_413_and_408(tmp_path: Path) -> None:
    from nomos.mcp_server.app import create_asgi_app
    from nomos.mcp_server.security import BodySizeLimitMiddleware

    assert BodySizeLimitMiddleware is not None
    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(
        config_file=str(catalog_path),
        host="127.0.0.1",
        max_request_bytes=128,
        body_read_timeout_seconds=0.05,
    )

    oversized = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + (b"x" * 256) + b'"}}'

    transport = httpx.ASGITransport(app=app)
    async with _run_asgi_lifespan(app):
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:9901",
        ) as client:
            resp_cl = await client.post("/mcp", headers=MCP_HEADERS, content=oversized)
            assert resp_cl.status_code == 413

    async with _run_asgi_lifespan(app):
        # Chunked streaming request with NO Content-Length header exceeding max_request_bytes -> 413
        chunks = [
            {"type": "http.request", "body": b"a" * 80, "more_body": True},
            {"type": "http.request", "body": b"b" * 80, "more_body": False},
        ]

        async def chunked_receive() -> dict[str, Any]:
            return chunks.pop(0) if chunks else {"type": "http.disconnect"}

        status_chunked, _, _ = await _call_raw_asgi_http(
            app,
            method="POST",
            path="/mcp",
            headers=[
                (b"host", b"127.0.0.1:9901"),
                (b"content-type", b"application/json"),
                (b"authorization", MCP_ACCOUNT_HEADERS["Authorization"].encode()),
            ],
            receive=chunked_receive,
        )
        assert status_chunked == 413

        # Stalled chunked body exceeding body_read_timeout_seconds -> 408
        first_sent = False

        async def stalled_receive() -> dict[str, Any]:
            nonlocal first_sent
            if not first_sent:
                first_sent = True
                return {"type": "http.request", "body": b"{", "more_body": True}
            await anyio.sleep(0.5)
            return {"type": "http.request", "body": b"}", "more_body": False}

        status_timeout, _, _ = await _call_raw_asgi_http(
            app,
            method="POST",
            path="/mcp",
            headers=[
                (b"host", b"127.0.0.1:9901"),
                (b"content-type", b"application/json"),
                (b"authorization", MCP_ACCOUNT_HEADERS["Authorization"].encode()),
            ],
            receive=stalled_receive,
        )
        assert status_timeout == 408


@pytest.mark.asyncio
async def test_credential_redaction_and_sanitized_validation_error(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from nomos.mcp_server.app import create_asgi_app
    from nomos.mcp_server.security import (
        RedactCredentials,
        install_credential_redaction,
        redact_validation_error,
    )

    install_credential_redaction()
    for logger_name in (
        "mcp.server.lowlevel.server",
        "mcp.server.streamable_http",
        "starlette",
        "uvicorn.error",
        "nomos",
    ):
        target_logger = logging.getLogger(logger_name)
        assert any(isinstance(flt, RedactCredentials) for flt in target_logger.filters), (
            f"RedactCredentials not installed on {logger_name}"
        )

    # Direct redact_validation_error check
    with pytest.raises(ValidationError) as exc_info:
        AuthorizeInput.model_validate(
            {
                "agent_id": "agent-1",
                "auth_token": "CANARY-SECRET-AUTH",
                "env": {"API_SECRET": "CANARY-ENV-SECRET"},  # pragma: allowlist secret
                "command": "ls",
                # missing working_directory triggers ValidationError
            }
        )
    sanitized = redact_validation_error(exc_info.value)
    assert "CANARY-" not in sanitized

    # End-to-end malformed council_authorize call over MCP with DEBUG logging enabled
    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    with caplog.at_level(logging.DEBUG):
        async with _open_mcp_session(app) as (session, _):
            res = await session.call_tool(
                "council_authorize",
                {
                    "agent_id": "agent-1",
                    "auth_token": "CANARY-SECRET-AUTH",
                    "env": {"API_SECRET": "CANARY-ENV-SECRET"},  # pragma: allowlist secret
                    "command": "ls -la",
                },
            )

    assert res.isError is True
    for item in res.content:
        assert "CANARY-" not in item.text
    assert "CANARY-" not in caplog.text
    for record in caplog.records:
        assert "CANARY-" not in record.getMessage()


@pytest.mark.asyncio
async def test_transport_security_settings_loopback_vs_wildcard(tmp_path: Path) -> None:
    from nomos.mcp_server.app import create_asgi_app
    from nomos.mcp_server.security import build_transport_security_settings

    loopback_sec = build_transport_security_settings("127.0.0.1")
    assert loopback_sec.enable_dns_rebinding_protection is True
    assert any("127.0.0.1" in h for h in loopback_sec.allowed_hosts)

    wildcard_sec = build_transport_security_settings(WILDCARD_HOST)
    assert wildcard_sec.enable_dns_rebinding_protection is False

    catalog_path = _write_multi_council_catalog(tmp_path, host="127.0.0.1")
    loopback_app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "qa", "version": "1.0"},
        },
    }

    async with _run_asgi_lifespan(loopback_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=loopback_app),
            base_url="http://127.0.0.1:9901",
        ) as client:
            ok_resp = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Host": "127.0.0.1:9901"},
                json=init_payload,
            )
            assert ok_resp.status_code == 200

            evil_resp = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Host": "evil.example:9901"},
                json=init_payload,
            )
            assert evil_resp.status_code == 421

    wildcard_catalog = _write_multi_council_catalog(tmp_path / "wildcard", host=WILDCARD_HOST)
    wildcard_app = create_asgi_app(config_file=str(wildcard_catalog), host=WILDCARD_HOST)
    async with _run_asgi_lifespan(wildcard_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wildcard_app),
            base_url="http://council:9901",
        ) as client:
            svc_resp = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Host": "council:9901"},
                json=init_payload,
            )
            assert svc_resp.status_code == 200


# ---------------------------------------------------------------------------
# 6. Concurrency, DeliveryTrace & Lifespan Drain
# ---------------------------------------------------------------------------


def test_workflow_max_concurrency_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    from nomos.mcp_server.security import workflow_max_concurrency

    monkeypatch.delenv("COUNCIL_WORKFLOW_MAX_CONCURRENCY", raising=False)
    assert workflow_max_concurrency() == 8

    monkeypatch.setenv("COUNCIL_WORKFLOW_MAX_CONCURRENCY", "0")
    assert workflow_max_concurrency() == 0

    monkeypatch.setenv("COUNCIL_WORKFLOW_MAX_CONCURRENCY", "4")
    assert workflow_max_concurrency() == 4


@pytest.mark.asyncio
async def test_max_concurrency_bounds_and_uncapped_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nomos.mcp_server.app import create_asgi_app

    active = 0
    max_active = 0
    expected_overlap = 2
    target_reached = anyio.Event()
    release = anyio.Event()
    original_request_scope = CouncilRegistry.request_scope

    @asynccontextmanager
    async def instrumented_request_scope(self: CouncilRegistry) -> AsyncIterator[Any]:
        nonlocal active, max_active
        if not request_agent_token.get():
            # Admission lookups happen outside the tool's concurrency limit.
            async with original_request_scope(self) as scope_val:
                yield scope_val
            return
        active += 1
        max_active = max(max_active, active)
        if active >= expected_overlap:
            target_reached.set()
        try:
            await release.wait()
            async with original_request_scope(self) as scope_val:
                yield scope_val
        finally:
            active -= 1

    monkeypatch.setattr(CouncilRegistry, "request_scope", instrumented_request_scope)

    catalog_path = _write_multi_council_catalog(tmp_path)
    capped_app = create_asgi_app(
        config_file=str(catalog_path),
        host="127.0.0.1",
        max_concurrency=2,
    )

    async def _run_burst(app: Any, count: int, target_overlap: int) -> None:
        nonlocal active, max_active, expected_overlap, target_reached, release
        active = 0
        max_active = 0
        expected_overlap = target_overlap
        target_reached = anyio.Event()
        release = anyio.Event()
        results: list[Any] = [None] * count

        async def _call(idx: int, session: ClientSession) -> None:
            results[idx] = await session.call_tool("council_get_public_key", {})

        async with _open_mcp_session(app) as (session, _):
            try:
                async with anyio.create_task_group() as tg:
                    for idx in range(count):
                        tg.start_soon(_call, idx, session)
                    with anyio.fail_after(5.0):
                        await target_reached.wait()
                    release.set()
            finally:
                release.set()
        assert all(res is not None and res.isError is False for res in results)

    await _run_burst(capped_app, 5, target_overlap=2)
    assert max_active == 2

    uncapped_app = create_asgi_app(
        config_file=str(catalog_path),
        host="127.0.0.1",
        max_concurrency=0,
    )
    await _run_burst(uncapped_app, 5, target_overlap=5)
    assert max_active == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_for_shutdown", [False, True], ids=["early-return", "after-trigger"])
async def test_lifespan_rejects_exit_without_shutdown_acknowledgement(
    wait_for_shutdown: bool,
) -> None:
    async def app(scope, receive, send):
        assert await receive() == {"type": "lifespan.startup"}
        await send({"type": "lifespan.startup.complete"})
        if wait_for_shutdown:
            assert await receive() == {"type": "lifespan.shutdown"}

    with pytest.raises(ExceptionGroup) as exc_info:
        async with _run_asgi_lifespan(app):
            pass

    assert exc_info.group_contains(RuntimeError, match="exited before shutdown acknowledgement")


@pytest.mark.asyncio
async def test_lifespan_enters_session_manager_and_retains_releases_registry_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nomos.mcp_server.app import create_asgi_app

    events: list[str] = []
    orig_retain = CouncilRegistry.retain_owner
    orig_release = CouncilRegistry.release_owner
    orig_run = StreamableHTTPSessionManager.run

    def tracked_retain(self: CouncilRegistry) -> None:
        events.append("retain_owner")
        return orig_retain(self)

    async def tracked_release(self: CouncilRegistry) -> None:
        events.append("release_owner")
        await orig_release(self)

    @asynccontextmanager
    async def tracked_run(self: StreamableHTTPSessionManager) -> AsyncIterator[None]:
        events.append("session_manager.enter")
        try:
            async with orig_run(self):
                yield
        finally:
            events.append("session_manager.exit")

    monkeypatch.setattr(CouncilRegistry, "retain_owner", tracked_retain)
    monkeypatch.setattr(CouncilRegistry, "release_owner", tracked_release)
    monkeypatch.setattr(StreamableHTTPSessionManager, "run", tracked_run)

    catalog_path = _write_multi_council_catalog(tmp_path)
    app = create_asgi_app(config_file=str(catalog_path), host="127.0.0.1")

    async with _open_mcp_session(app) as (session, _):
        res = await session.call_tool("council_list_councils", {})
        _assert_success_json_and_structured_content(res)
        assert events[:2] == ["retain_owner", "session_manager.enter"]

    assert events == [
        "retain_owner",
        "session_manager.enter",
        "session_manager.exit",
        "release_owner",
    ]
