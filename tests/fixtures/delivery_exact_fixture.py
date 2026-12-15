# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""In-process native MCP fixture; HTTPX ASGI transport, no sockets."""

import asyncio
import importlib.metadata as md
import json
import logging
import os
from contextlib import asynccontextmanager
from functools import partialmethod
from pathlib import Path
from unittest.mock import patch

import anyio
import httpx
import uvloop
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from nomos.mcp_server import app as mcp_app
from nomos.mcp_server.delivery_trace import DeliverySink, current_trace
from nomos.service import registry as service_registry
from nomos.service.council_service import CouncilService
from nomos.service.schemas import AuthorizeOutput
from tests.fixtures.mcp_account import init_test_account

logging.disable(logging.CRITICAL)
seen: list[str] = []


def _write_catalog(directory: Path) -> str:
    catalog_path = directory / "fixture-catalog.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "shared": {
                    "require_auth": False,
                    "require_council_membership": False,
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
    return str(catalog_path)


@asynccontextmanager
async def _run_asgi_lifespan(app):
    """Drive ASGI lifespan startup/shutdown around in-process HTTPX tests."""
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


async def startup_failures(catalog_path: str) -> int:
    cases = 0
    trace_dir = os.environ["NOMOS_DELIVERY_TRACE_DIRECTORY"]
    for failure in (RuntimeError, asyncio.CancelledError):
        expected = failure("controlled route setup failure")
        sink = DeliverySink(trace_dir)

        def bad_handlers(*args, _expected=expected, **kwargs):
            raise _expected

        with patch.object(mcp_app, "register_server_handlers", bad_handlers):
            try:
                mcp_app.create_asgi_app(catalog_path, host="127.0.0.1", delivery_sink=sink)
            except BaseException as exc:
                assert exc is expected
            else:
                raise AssertionError("handler registration failure was lost")
        assert sink.closed.is_set() and sink.file.closed and not sink.thread.is_alive()
        cases += 1

    for target in ("create_mcp_server", "BodySizeLimitMiddleware"):
        expected = RuntimeError("controlled app setup failure")
        sink = DeliverySink(trace_dir)

        def bad_setup(*args, _expected=expected, **kwargs):
            raise _expected

        with patch.object(mcp_app, target, bad_setup):
            try:
                mcp_app.create_asgi_app(catalog_path, host="127.0.0.1", delivery_sink=sink)
            except BaseException as exc:
                assert exc is expected
            else:
                raise AssertionError("app setup failure was lost")
        assert sink.closed.is_set() and sink.file.closed and not sink.thread.is_alive()
        cases += 1

    return cases


async def main() -> None:
    trace_dir = Path(os.environ["NOMOS_DELIVERY_TRACE_DIRECTORY"])
    catalog_path = _write_catalog(trace_dir)
    startup_cases = await startup_failures(catalog_path)

    service_registry._registries.clear()
    sink = DeliverySink(str(trace_dir))

    async def fake_authorize(self, input_data, enable_debate=False, max_debate_rounds=1):
        trace = current_trace()
        assert trace is not None
        seen.append(trace.http_id)
        return AuthorizeOutput(
            api_version=input_data.api_version,
            council_id=input_data.council_id or "council-a",
            status="approved",
            decision_id="intent-fixture",
            writ_id="writ-fixture",
        )

    with (
        patch.object(CouncilService, "_authorize", fake_authorize),
        patch.object(
            CouncilService,
            "init_stores",
            partialmethod(init_test_account, expected_token="CANARY_HEADER_SECRET"),
        ),
    ):
        app = mcp_app.create_asgi_app(
            catalog_path,
            host="127.0.0.1",
            port=8000,
            delivery_sink=sink,
        )

        async def request() -> None:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                headers={
                    "X-Nomos-Stress-Request-ID": "abcdef012345:7",
                    "Authorization": "Bearer CANARY_HEADER_SECRET",
                },
            ) as client:
                async with streamable_http_client(
                    "http://127.0.0.1:8000/mcp", http_client=client
                ) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        result = await session.call_tool(
                            "council_authorize",
                            {
                                "agent_id": "agent-fixture",
                                "command": "/bin/echo ok",
                                "working_directory": "/workspace",
                            },
                        )
                        assert not result.isError
                        payload = json.loads(result.content[0].text)
                        assert payload["status"] == "approved"
                        assert payload["writ_id"] == "writ-fixture"

        async with _run_asgi_lifespan(app):
            await asyncio.wait_for(asyncio.gather(request(), request()), timeout=10)

    counts = sink.close()
    events = [json.loads(line) for line in sink.path.read_text(encoding="utf-8").splitlines()]
    approved = [e for e in events if e["event"] == "authorize_output_ready"]
    assert len(approved) == 2 and len(set(seen)) == 2
    assert {e["http_trace_id"] for e in approved} == set(seen)
    assert all(e["logical_id"] == "abcdef012345:7" for e in approved)
    assert all(e["intent_id"] == "intent-fixture" for e in approved)
    call = [e for e in events if e["event"] == "mcp_handler_return" and e["method"] == "tools/call"]
    lists = [
        e for e in events if e["event"] == "mcp_handler_return" and e["method"] == "tools/list"
    ]
    assert len(call) == len(lists) == 2
    assert {e["http_trace_id"] for e in call} == set(seen)
    assert not set(seen).intersection(e["http_trace_id"] for e in lists)
    assert len({e["rpc_id"] for e in call}) == 1
    assert not counts["dropped"] and not counts["abandoned"] and not counts["pending"]
    assert not counts["write_failures"] and not counts["writer_alive"]
    assert "CANARY_HEADER_SECRET" not in json.dumps(events)
    assert not any(e.get("trace_dropped", 0) or e.get("observer_failures", 0) for e in events)
    report = {
        "passed": True,
        "client_results": 2,
        "authorize_output_events": 2,
        "authorize_http_traces": len(set(seen)),
        "total_http_traces": len(
            {e["http_trace_id"] for e in events if e["event"] == "http_enter"}
        ),
        "trace_file": sink.path.name,
        "startup_failure_cases": startup_cases,
        "native_mcp_server": True,
        "public_authorize_boundary": True,
        "business_implementation": "controlled fixture",
        "network": "none; HTTPX ASGITransport only",
        "versions": {
            name: md.version(name)
            for name in [
                "mcp",
                "starlette",
                "httpx",
                "sse-starlette",
                "uvicorn",
            ]
        },
        "loop": type(asyncio.get_running_loop()).__module__
        + "."
        + type(asyncio.get_running_loop()).__name__,
        "sink": counts,
    }
    (trace_dir / "fixture-result.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report))


if __name__ == "__main__":
    uvloop.run(main())
