# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""The council sizes per-tool MCP concurrency from the environment and redacts secrets."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, Field, ValidationError

from nomos.mcp_server import app as mcp_app
from nomos.mcp_server import security
from nomos.service import registry as service_registry
from nomos.service.council_service import CouncilService
from nomos.service.schemas import CouncilManagementOutput
from tests.fixtures.mcp_account import MCP_ACCOUNT_HEADERS, init_test_account
from tests.test_council_registry import _write_catalog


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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 8), ("", 8), ("32", 32), (" 16 ", 16), ("0", 0), ("-4", 0), ("lots", 8)],
)
def test_workflow_max_concurrency_reads_the_environment(monkeypatch, raw, expected) -> None:
    if raw is None:
        monkeypatch.delenv(security.WORKFLOW_MAX_CONCURRENCY_ENV, raising=False)
    else:
        monkeypatch.setenv(security.WORKFLOW_MAX_CONCURRENCY_ENV, raw)
    assert security.workflow_max_concurrency() == expected


@pytest.mark.asyncio
async def test_per_tool_concurrency_cap_honors_env_and_explicit_override(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(CouncilService, "init_stores", init_test_account)
    monkeypatch.setattr(service_registry, "_registries", {})
    monkeypatch.delenv("NOMOS_DELIVERY_TRACE", raising=False)
    catalog = str(_write_catalog(tmp_path))

    active = 0
    max_active = 0

    def slow_list(self, input_data):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            time.sleep(0.05)
            return CouncilManagementOutput(success=True, default_council_id="council-a")
        finally:
            active -= 1

    monkeypatch.setattr(
        "nomos.service.management.CatalogManagementService.list_councils", slow_list
    )

    # 1. Env var COUNCIL_WORKFLOW_MAX_CONCURRENCY=2 caps in-flight calls to 2.
    monkeypatch.setenv(security.WORKFLOW_MAX_CONCURRENCY_ENV, "2")
    app = mcp_app.create_asgi_app(catalog, host="127.0.0.1")
    async with _run_asgi_lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:9901", headers=MCP_ACCOUNT_HEADERS
        ) as http:
            async with (
                streamable_http_client("http://127.0.0.1:9901/mcp", http_client=http) as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                results_1 = await asyncio.gather(
                    *(session.call_tool("council_list_councils", {}) for _ in range(4))
                )
    assert len(results_1) == 4
    assert all(not r.isError for r in results_1)
    assert max_active <= 2

    # 2. Explicit max_concurrency=1 overrides the environment setting.
    active = 0
    max_active = 0
    explicit_app = mcp_app.create_asgi_app(catalog, host="127.0.0.1", max_concurrency=1)
    async with _run_asgi_lifespan(explicit_app):
        transport = httpx.ASGITransport(app=explicit_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:9901", headers=MCP_ACCOUNT_HEADERS
        ) as http:
            async with (
                streamable_http_client("http://127.0.0.1:9901/mcp", http_client=http) as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                results_2 = await asyncio.gather(
                    *(session.call_tool("council_list_councils", {}) for _ in range(3))
                )
    assert len(results_2) == 3
    assert all(not r.isError for r in results_2)
    assert max_active == 1


def test_credentials_are_redacted_from_mcp_error_logs(caplog) -> None:
    security.install_credential_redaction()
    security.install_credential_redaction()  # idempotent
    mcp_logger = logging.getLogger("mcp.server.lowlevel.server")
    assert sum(isinstance(f, security.RedactCredentials) for f in mcp_logger.filters) == 1

    with caplog.at_level(logging.ERROR, logger="mcp.server.lowlevel.server"):
        mcp_logger.error(
            "Error executing tool with input: %s",
            "api_version='v1' auth_token='not-a-real-token' agent_id='agent-developer'",
        )
    text = caplog.records[-1].getMessage()
    assert "not-a-real-token" not in text
    assert "auth_token='[redacted]'" in text
    assert "agent_id='agent-developer'" in text


def _mcp_error_text(caplog, *args: object) -> str:
    security.install_credential_redaction()
    mcp_logger = logging.getLogger("mcp.server.lowlevel.server")
    with caplog.at_level(logging.ERROR, logger="mcp.server.lowlevel.server"):
        mcp_logger.error("Error executing tool with input: %s. Error: %s", *args)
    return caplog.records[-1].getMessage()


def _failed_authorize_input() -> dict[str, object]:
    return {
        "auth_token": "CANARY-TOKEN",
        "agent_id": "agent-developer",
        "command": "deploy --region us-west",
        "env": {
            "API_KEY": "CANARY-API",  # pragma: allowlist secret
            "GITHUB_TOKEN": "CANARY-GH",
            "REGION": "CANARY-PLAIN",
        },
        "tool_call": {
            "arguments": {"db_password": "CANARY-DB", "path": "/srv"},  # pragma: allowlist secret
        },
    }


@pytest.mark.parametrize("as_model", [False, True])
def test_a_failed_authorize_logs_no_credential_or_environment_value(caplog, as_model) -> None:
    """The tool input may be logged as a mapping or a Pydantic model."""

    class Input(BaseModel):
        auth_token: str
        agent_id: str
        command: str
        env: dict[str, str]
        tool_call: dict[str, dict[str, str]]

    value = _failed_authorize_input()
    text = _mcp_error_text(caplog, Input(**value) if as_model else value, RuntimeError("boom"))

    assert "CANARY" not in text
    # What identifies the failed call stays readable.
    assert "agent-developer" in text and "deploy --region us-west" in text
    assert "/srv" in text and "boom" in text


@pytest.mark.parametrize(
    "logged",
    [
        # pragma: allowlist nextline secret
        "auth_token='CANARY' agent_id='agent-developer' env={'API_KEY': 'CANARY', 'H': 'CANARY'}",
        "{'auth_token': 'CANARY', 'agent_id': 'agent-developer', 'env': {'A_TOKEN': 'CANARY'}}",
        '{"agent_id": "agent-developer", "password": "CANARY", "env": {"X": "CANARY"}}',
        "agent_id='agent-developer' MY_API_KEY=CANARY client_secret: CANARY",
        "agent_id='agent-developer' env={'BRACE': 'CANARY}CANARY', 'HOME': 'CANARY'}",
    ],
)
def test_already_formatted_input_is_redacted_by_pattern(caplog, logged) -> None:
    text = _mcp_error_text(caplog, logged, RuntimeError("boom"))

    assert "CANARY" not in text
    assert "agent-developer" in text and "boom" in text


def test_credentials_under_other_names_and_shapes_are_masked(caplog) -> None:
    value = {
        "agent_id": "agent-developer",
        "tool_call": {
            "arguments": {
                "headers": {
                    "Authorization": "Bearer CANARY-AUTH",
                    "Cookie": "sid=CANARY-COOKIE",
                    "X-Api-Key": "CANARY-XKEY",
                },
                "private_key": "CANARY-PEM",  # pragma: allowlist secret
                "passphrase": "CANARY-PHRASE",
                "passwd": "CANARY-PASSWD",  # pragma: allowlist secret
                "environment": {"PATH": "CANARY-ENVIRONMENT"},
                "variables": [{"name": "API_KEY", "value": "CANARY-PAIR"}],
                "url": "https://deploy:CANARY-URL@registry.invalid/v2/",  # pragma: allowlist secret
                "path": "/srv",
            }
        },
    }
    text = _mcp_error_text(caplog, value, RuntimeError("boom"))

    assert "CANARY" not in text
    assert "agent-developer" in text and "/srv" in text and "registry.invalid" in text


@pytest.mark.parametrize(
    "logged",
    [
        "agent_id='agent-developer' {'tokens': ['CANARY', 'CANARY']}",
        "agent_id='agent-developer' {'secrets': {'a': 'CANARY', 'b': 'CANARY'}}",
        "agent_id='agent-developer' X-Api-Key: CANARY",
        "agent_id='agent-developer' environment={'A': 'CANARY'}",
    ],
)
def test_bracketed_and_hyphenated_text_forms_are_masked(caplog, logged) -> None:
    text = _mcp_error_text(caplog, logged, RuntimeError("boom"))

    assert "CANARY" not in text
    assert "agent-developer" in text and "boom" in text


@pytest.mark.parametrize(
    "logged",
    [
        "agent_id='agent-developer' Authorization: Bearer CANARY",
        "agent_id='agent-developer' Authorization=Basic CANARY",
        "agent_id='agent-developer' authorization: token CANARY",
        "agent_id='agent-developer' 'Proxy-Authorization': 'Basic CANARY'",
        "agent_id='agent-developer' X-Upstream-Token: bearer CANARY, retry=2",
        "agent_id='agent-developer' retrying with Bearer CANARY",
        "agent_id='agent-developer' retrying with bearer CANARY",
        "agent_id='agent-developer' sent Basic CANARY to the proxy",
    ],
)
def test_a_credential_that_follows_its_scheme_word_is_masked(caplog, logged) -> None:
    """Header text carries the scheme first: the value after it is the credential."""
    text = _mcp_error_text(caplog, logged, RuntimeError("boom"))

    assert "CANARY" not in text
    assert "agent-developer" in text and "boom" in text


def test_the_ordinary_word_basic_is_left_alone(caplog) -> None:
    text = _mcp_error_text(caplog, "a basic check of agent-developer failed", RuntimeError("boom"))

    assert "a basic check of agent-developer failed" in text


@pytest.mark.parametrize(
    "hostile",
    [
        "Bearer " * 60_000,
        "Bearer" + " " * 400_000,
        ("Basic" + " " * 1_000 + ",") * 400,
        "authorization: bearer" + " " * 400_000 + ",",
        ("api_key=token" + " " * 1_000 + ",") * 400,
        "authorization:bearer " * 20_000,
    ],
    ids=["schemes", "scheme-spaces", "scheme-runs", "field-spaces", "field-runs", "fields"],
)
def test_scheme_redaction_time_stays_linear_on_hostile_text(caplog, hostile) -> None:
    started = time.perf_counter()
    text = _mcp_error_text(caplog, "agent-developer " + hostile, RuntimeError("boom"))

    assert time.perf_counter() - started < 5
    assert "agent-developer" in text


def test_redaction_time_stays_linear_on_hostile_text(caplog) -> None:
    """A long unbroken run of credential words must not stall the event loop."""
    hostile = {"description": "token" * 80_000, "agent_id": "agent-developer"}  # 400 KB
    started = time.perf_counter()
    text = _mcp_error_text(caplog, hostile, RuntimeError("boom"))

    assert time.perf_counter() - started < 5
    assert "agent-developer" in text


def test_a_failing_redaction_withholds_the_record_and_never_raises(caplog) -> None:
    cyclic: dict[str, object] = {"auth_token": "CANARY"}
    cyclic["self"] = cyclic

    text = _mcp_error_text(caplog, cyclic, RuntimeError("boom"))

    assert "CANARY" not in text
    assert "redaction failed" in text


def test_the_input_a_validation_error_quotes_is_masked(caplog) -> None:
    """Validation errors repeat input values; log redaction strips them."""

    class Input(BaseModel):
        auth_token: str = Field(max_length=8)
        timeout: int
        env: dict[str, str]

    value = {
        "auth_token": "CANARY-TOKEN-TOO-LONG",
        # A value that itself contains what ends the quoted input.
        "timeout": "1, input_type=str] CANARY-TAIL",
        "env": {"REGION": ["CANARY-PLAIN"]},
    }
    with pytest.raises(ValidationError) as raised:
        Input(**value)
    assert str(raised.value).count("CANARY") == 3

    text = _mcp_error_text(caplog, {"agent_id": "agent-developer"}, raised.value)

    assert "CANARY" not in text
    # Which field failed, and why, stays readable.
    assert "auth_token" in text and "string_too_long" in text
    assert "env.REGION" in text and "agent-developer" in text


def test_quoted_input_redaction_time_stays_linear_on_hostile_text(caplog) -> None:
    hostile = "agent-developer " + "input_value=" * 40_000  # 480 KB, never terminated
    started = time.perf_counter()
    text = _mcp_error_text(caplog, hostile, RuntimeError("boom"))

    assert time.perf_counter() - started < 5
    assert "agent-developer" in text


def _mcp_exception_output(caplog, argument: object, error: Exception) -> str:
    """What a handler writes for a record logged with the active exception."""
    security.install_credential_redaction()
    mcp_logger = logging.getLogger("mcp.server.lowlevel.server")
    with caplog.at_level(logging.ERROR, logger="mcp.server.lowlevel.server"):
        try:
            raise error
        except Exception:
            mcp_logger.exception("Error executing tool with input: %s", argument)
    # The handler's formatter appends the traceback to the message.
    return caplog.text


def test_a_logged_traceback_carries_no_credential(caplog) -> None:
    """The traceback is rendered from the exception, after the filter has run."""

    class Input(BaseModel):
        auth_token: str = Field(max_length=8)

    try:
        Input(auth_token="CANARY-TOKEN-TOO-LONG")
    except ValidationError as exc:
        error = exc
    assert "CANARY" in str(error)  # the error quotes the input it rejected

    output = _mcp_exception_output(caplog, {"agent_id": "agent-developer"}, error)

    assert "CANARY" not in output
    assert "Error executing tool with input" in output
    assert "agent-developer" in output


def test_a_withheld_record_carries_no_traceback_either(caplog) -> None:
    cyclic: dict[str, object] = {"auth_token": "CANARY"}
    cyclic["self"] = cyclic

    output = _mcp_exception_output(caplog, cyclic, RuntimeError("refused token CANARY-ERROR"))

    assert "CANARY" not in output
    assert "redaction failed" in output


@pytest.mark.asyncio
async def test_a_failed_authorize_call_through_the_server_logs_no_credential(
    caplog, monkeypatch, tmp_path
) -> None:
    """Server setup installs RedactCredentials so failed MCP tool calls never log secrets."""
    watched_loggers = [
        logging.getLogger(name) for name in ("mcp.server.lowlevel.server", "nomos.mcp_server")
    ]
    for watched in watched_loggers:
        monkeypatch.setattr(watched, "filters", [])
    monkeypatch.setattr(CouncilService, "init_stores", init_test_account)
    monkeypatch.setattr(service_registry, "_registries", {})
    monkeypatch.delenv("NOMOS_DELIVERY_TRACE", raising=False)
    caplog.set_level(logging.DEBUG)

    catalog = str(_write_catalog(tmp_path))
    app = mcp_app.create_asgi_app(catalog, host="127.0.0.1", port=8000)
    assert all(
        any(isinstance(f, security.RedactCredentials) for f in watched.filters)
        for watched in watched_loggers
    )

    arguments = {
        "api_version": "v1",
        "auth_token": "CANARY-TOKEN",
        "agent_id": "agent-developer",
        "council_id": "no-such-council",
        "command": "deploy --region us-west",
        "working_directory": "/srv",
        "env": {"API_KEY": "CANARY-API", "REGION": "CANARY-PLAIN"},  # pragma: allowlist secret
    }
    bad_validation_args = {
        "api_version": "v1",
        "auth_token": "CANARY-VAL-TOKEN",
        "agent_id": "agent-developer",
        "command": "",
        "working_directory": "",
        "env": {"API_KEY": "CANARY-VAL-ENV"},  # pragma: allowlist secret
    }

    async with _run_asgi_lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8000", headers=MCP_ACCOUNT_HEADERS
            ) as client,
            streamable_http_client("http://127.0.0.1:8000/mcp", http_client=client) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            result = await session.call_tool("council_authorize", arguments)
            bad = await session.call_tool("council_authorize", bad_validation_args)

    assert result.isError and "Unknown council_id" in result.content[0].text
    assert bad.isError and "Input validation error" in bad.content[0].text
    # This test's own client traces the request it sends; that is not the server's log.
    logged = "\n".join(
        record.getMessage() for record in caplog.records if not record.name.startswith("mcp.client")
    )
    assert "Error executing tool council_authorize" in logged
    assert "Input validation failed for tool council_authorize" in logged
    assert "Unknown council_id" in logged
    assert "CANARY" not in logged
