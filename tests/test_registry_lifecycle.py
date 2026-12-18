# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Registry lifecycle through the native MCP tool dispatch surface."""

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import ClassVar

import pytest
import yaml
from mcp import types
from mcp.server.lowlevel import Server
from redis.exceptions import ConnectionError as RedisConnectionError

from nomos.auth.authenticator import AgentIdentity
from nomos.config.settings import load_council_catalog
from nomos.mcp_server import app as mcp_app
from nomos.mcp_server import tools as mcp_tools
from nomos.service import management as service_management
from nomos.service.council_service import CouncilService
from nomos.service.errors import DependencyUnavailableError
from nomos.service.registry import CouncilRegistry
from nomos.service.schemas import AuthorizeInput, ProposeIntentInput
from tests.test_council_registry import _write_catalog


class FakeService:
    instances: ClassVar[list] = []
    init_release = None
    init_entered = None

    def __init__(self, settings, limiter_pool=None, **kwargs):
        self.settings = settings
        self.closed = asyncio.Event()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.active = False
        self.initialized = False
        self.read_entered = threading.Event()
        self.read_release = threading.Event()
        type(self).instances.append(self)

    async def init_redis(self):
        if len(type(self).instances) == 1 and type(self).init_release is not None:
            type(self).init_entered.set()
            await type(self).init_release.wait()
        self.initialized = True

    async def aclose(self):
        assert self.initialized and not self.active
        self.closed.set()

    async def authorize(self, input_data, **kwargs):
        return await self._review()

    async def propose_intent(self, input_data, **kwargs):
        return await self._review()

    async def _review(self):
        self.active = True
        self.entered.set()
        try:
            await self.release.wait()
            assert not self.closed.is_set()
            return SimpleNamespace(model_dump_json=lambda: '{"done":true}')
        finally:
            self.active = False

    async def ledger_read_error(self, auth_token):
        return None

    def get_ledger_page(self, input_data):
        self.active = True
        self.read_entered.set()
        try:
            self.read_release.wait(3)
            assert not self.closed.is_set()
            return SimpleNamespace(model_dump_json=lambda: '{"entries":[]}')
        finally:
            self.active = False


@pytest.fixture
def registry(tmp_path, monkeypatch):
    FakeService.instances = []
    FakeService.init_release = FakeService.init_entered = None
    monkeypatch.setattr("nomos.service.registry.CouncilService", FakeService)
    path = _write_catalog(tmp_path)
    reg = CouncilRegistry(load_council_catalog(str(path)), path)

    async def fake_get_registry(*args, **kwargs):
        return reg

    monkeypatch.setattr(mcp_tools, "get_registry", fake_get_registry)
    monkeypatch.setattr(mcp_app, "get_registry", fake_get_registry)
    return reg


def _change(registry):
    path = registry._catalog_path
    data = yaml.safe_load(path.read_text())
    data["shared"]["metadata"] = {"changed": True}
    path.write_text(yaml.safe_dump(data))


def _request_args(authorize: bool) -> dict:
    common = {
        "agent_id": "agent",
        "council_id": "council-a",
        "description": "Read workspace for test",
        "target_resource": "/workspace",
        "justification": "lifecycle test",
    }
    if authorize:
        return {**common, "command": "pwd", "working_directory": "/workspace"}
    return common


def _call_tool_task(server: Server, name: str, arguments: dict) -> asyncio.Task:
    handler = server.request_handlers[types.CallToolRequest]
    req = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
    return asyncio.create_task(handler(req))


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(_poll(), timeout=timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,authorize",
    [
        ("council_authorize", True),
        ("council_v1_authorize", True),
        ("council_v2_authorize", True),
        ("council_propose_intent", False),
        ("council_v1_propose_intent", False),
        ("council_v2_propose_intent", False),
    ],
)
async def test_registered_alias_holds_old_service_across_reload(registry, name, authorize):
    registry.retain_owner()
    server = Server("test-council")
    mcp_tools.register_server_handlers(server, config_file="ignored")

    request = _call_tool_task(server, name, _request_args(authorize))
    await _wait_until(lambda: bool(FakeService.instances))
    old = FakeService.instances[0]
    try:
        await asyncio.wait_for(old.entered.wait(), 2)
    except TimeoutError:
        if request.done():
            request.result()
        request.cancel()
        raise
    assert registry._lease_counts[old] == 1
    _change(registry)
    assert await registry.reload_if_changed()
    new = await registry.get("council-a")
    assert new is not old and not old.closed.is_set()
    old.release.set()
    result = await request
    assert not result.root.isError
    assert json.loads(result.root.content[0].text) == {"done": True}
    await asyncio.wait_for(old.closed.wait(), 1)
    await registry.release_owner()
    assert new.closed.is_set()


@pytest.mark.asyncio
async def test_multiple_tool_owners_drain_callback_before_shutdown(registry):
    registry.retain_owner()
    registry.retain_owner()
    server = Server("test-council")
    mcp_tools.register_server_handlers(server, config_file="ignored")

    request = _call_tool_task(server, "council_authorize", _request_args(True))
    await _wait_until(lambda: bool(FakeService.instances))
    service = FakeService.instances[0]
    await service.entered.wait()
    await registry.release_owner()
    assert not registry._closed
    close = asyncio.create_task(registry.release_owner())
    await asyncio.sleep(0)
    close.cancel()
    await asyncio.sleep(0)
    close.cancel()
    assert not service.closed.is_set()
    service.release.set()
    await request
    with pytest.raises(asyncio.CancelledError):
        await close
    assert service.closed.is_set()


@pytest.mark.asyncio
async def test_cancelled_registered_read_keeps_lease_until_thread_returns(registry):
    registry.retain_owner()
    server = Server("test-council")
    mcp_tools.register_server_handlers(server, config_file="ignored")

    request = _call_tool_task(server, "council_ledger_page", {"council_id": "council-a"})
    await _wait_until(lambda: bool(FakeService.instances))
    service = FakeService.instances[0]
    await _wait_until(service.read_entered.is_set)
    request.cancel()
    await asyncio.sleep(0)
    request.cancel()
    close = asyncio.create_task(registry.release_owner())
    await asyncio.sleep(0.01)
    assert not request.done() and not service.closed.is_set()
    service.read_release.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    await close
    assert service.closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "storage_method"),
    [
        ("council_ledger_page", "get_ledger_page"),
        ("council_ledger_get", "get_ledger_entry"),
    ],
)
@pytest.mark.parametrize(
    ("identity", "auth_unavailable", "expected_error"),
    [
        (None, False, "Ledger authentication required"),
        (None, True, "Ledger authentication service unavailable"),
        (
            AgentIdentity("worker", "", {"tool:write"}, {"council-a"}),
            False,
            "Ledger read permission required for this Council",
        ),
        (
            AgentIdentity("reader", "", {"ledger:read"}, {"council-b"}),
            False,
            "Ledger read permission required for this Council",
        ),
        (AgentIdentity("reader", "", {"ledger:read"}, {"council-a"}), False, ""),
    ],
    ids=["missing-identity", "store-unavailable", "missing-grant", "wrong-council", "reader"],
)
async def test_registered_ledger_tools_authorize_before_reading(
    registry, monkeypatch, tool_name, storage_method, identity, auth_unavailable, expected_error
):
    reads = []

    async def authenticate(service, token):
        assert token == "fixture-reader"
        if auth_unavailable:
            raise RedisConnectionError("fixture store offline")
        return identity

    def read(service, request):
        reads.append(request)
        return SimpleNamespace(model_dump_json=lambda: '{"read":true}')

    monkeypatch.setattr(FakeService, "_authenticate", authenticate, raising=False)
    monkeypatch.setattr(FakeService, "council_id", "council-a", raising=False)
    monkeypatch.setattr(FakeService, "ledger_read_error", CouncilService.ledger_read_error)
    monkeypatch.setattr(FakeService, storage_method, read, raising=False)
    args = {"council_id": "council-a", "auth_token": "fixture-reader"}
    if tool_name == "council_ledger_get":
        args["sequence"] = 0
    server = Server("test-council")
    mcp_tools.register_server_handlers(server, config_file="ignored")
    try:
        response = await _call_tool_task(server, tool_name, args)
        assert not response.root.isError
        result = json.loads(response.root.content[0].text)
        if expected_error:
            assert result["error"] == expected_error
            assert reads == []
        else:
            assert result == {"read": True}
            assert len(reads) == 1
    finally:
        await registry.aclose()


@pytest.mark.asyncio
async def test_delayed_initialization_cannot_install_old_generation(registry):
    FakeService.init_release = asyncio.Event()
    FakeService.init_entered = asyncio.Event()

    async def select():
        async with registry.request_scope():
            return await registry.get("council-a")

    first = asyncio.create_task(select())
    await FakeService.init_entered.wait()
    old = FakeService.instances[0]
    _change(registry)
    assert await registry.reload_if_changed()
    new = await select()
    assert new is not old
    assert not old.closed.is_set()
    FakeService.init_release.set()
    assert await first is new
    await asyncio.wait_for(old.closed.wait(), 1)
    assert registry._services["council-a"] is new
    await registry.aclose()


@pytest.mark.asyncio
async def test_nested_and_inherited_closed_scopes_do_not_lose_leases(registry):
    late = asyncio.Event()

    async def child():
        await late.wait()
        with pytest.raises(RuntimeError, match="scope has already closed"):
            await registry.get("council-a")
        async with registry.request_scope():
            return await registry.get("council-a")

    async with registry.request_scope():
        service = await registry.get("council-a")
        async with registry.request_scope():
            assert await registry.get("council-a") is service
            assert registry._lease_counts[service] == 1
        task = asyncio.create_task(child())
    assert not registry._lease_counts
    late.set()
    assert await task is service
    assert not registry._lease_counts
    await registry.aclose()


@pytest.mark.asyncio
async def test_every_registered_tool_exposes_metadata_and_dispatch_handler(tmp_path):
    assert len(mcp_tools.TOOL_SPECS) == 19
    metadata = mcp_tools.list_tool_metadata()
    assert len(metadata) == len(mcp_tools.TOOL_SPECS)
    assert all(spec.name.startswith("council_") for spec in mcp_tools.TOOL_SPECS)
    assert all(spec.is_workflow for spec in mcp_tools.TOOL_SPECS)

    server, _ = mcp_app.create_mcp_server(str(_write_catalog(tmp_path)), host="127.0.0.1")
    list_handler = server.request_handlers[types.ListToolsRequest]
    listed = await list_handler(types.ListToolsRequest())
    assert [tool.name for tool in listed.root.tools] == [spec.name for spec in mcp_tools.TOOL_SPECS]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,arguments,method,asynchronous",
    [
        (
            "council_check_status",
            {"council_id": "council-a", "intent_id": "intent-test"},
            "read_intent_status",
            True,
        ),
        (
            "council_pending_approvals",
            {"council_id": "council-a"},
            "read_pending_approvals",
            True,
        ),
        (
            "council_get_public_key",
            {"council_id": "council-a"},
            "get_public_key",
            False,
        ),
        (
            "council_ledger_get",
            {"council_id": "council-a", "sequence": 0},
            "get_ledger_entry",
            False,
        ),
        (
            "council_check_writ_status",
            {"council_id": "council-a", "writ_id": "writ-test"},
            "check_writ_status",
            True,
        ),
    ],
)
async def test_registered_read_status_paths_hold_request_lease(
    registry, monkeypatch, name, arguments, method, asynchronous
):
    def result(service, *args):
        assert registry._lease_counts[service] == 1
        return SimpleNamespace(model_dump_json=lambda: '{"leased":true}')

    async def async_result(service, *args):
        await asyncio.sleep(0)
        return result(service, *args)

    monkeypatch.setattr(
        FakeService, method, async_result if asynchronous else result, raising=False
    )
    registry.retain_owner()
    server = Server("test-council")
    mcp_tools.register_server_handlers(server, config_file="ignored")

    response = await _call_tool_task(server, name, arguments)
    assert not response.root.isError
    assert json.loads(response.root.content[0].text) == {"leased": True}
    await registry.release_owner()
    assert FakeService.instances[0].closed.is_set()


@pytest.mark.asyncio
async def test_registered_management_tool_does_not_load_runtime_registry(registry, monkeypatch):
    observed = []

    def catalog():
        observed.append(True)
        return registry._catalog

    monkeypatch.setattr(
        service_management,
        "store_for_config",
        lambda _: SimpleNamespace(load_catalog=catalog, list_councils=lambda **_: []),
    )

    async def forbidden(*args, **kwargs):
        raise AssertionError("management eagerly loaded runtime registry")

    monkeypatch.setattr(mcp_tools, "get_registry", forbidden)
    server = Server("test-council")
    mcp_tools.register_server_handlers(server, config_file="ignored")

    response = await _call_tool_task(server, "council_list_councils", {})
    assert not response.root.isError
    assert json.loads(response.root.content[0].text)["success"] is True
    assert observed == [True] and registry._owners == 0
    await registry.aclose()


@pytest.mark.asyncio
async def test_child_scope_owns_lease_after_parent_scope_exits(registry):
    ready = asyncio.Event()
    release = asyncio.Event()

    async def child():
        with pytest.raises(RuntimeError, match="Child tasks"):
            await registry.get("council-a")
        async with registry.request_scope():
            selected = await registry.get("council-a")
            ready.set()
            await release.wait()
            assert not selected.closed.is_set()

    async with registry.request_scope():
        service = await registry.get("council-a")
        task = asyncio.create_task(child())
        await ready.wait()
        assert registry._lease_counts[service] == 2
    assert registry._lease_counts[service] == 1
    closing = asyncio.create_task(registry.aclose())
    await asyncio.sleep(0)
    assert not service.closed.is_set()
    release.set()
    await task
    await closing
    assert service.closed.is_set()


@pytest.mark.asyncio
async def test_reload_during_auth_retry_drains_old_service_and_reselects(registry, monkeypatch):
    async def retry(self):
        self.active = True
        self.entered.set()
        await self.release.wait()
        self.active = False

    monkeypatch.setattr(FakeService, "auth_available", True, raising=False)
    monkeypatch.setattr(FakeService, "retry_authentication", retry, raising=False)
    old = await registry.get()
    old.auth_available = False
    monkeypatch.setattr("nomos.service.registry.monotonic", lambda: 100.0)
    with pytest.raises(DependencyUnavailableError):
        await registry.get_transport_auth_service()
    monkeypatch.setattr("nomos.service.registry.monotonic", lambda: 110.0)
    selection = asyncio.create_task(registry.get_transport_auth_service())
    await asyncio.wait_for(old.entered.wait(), timeout=2)
    _change(registry)
    assert await registry.reload_if_changed()
    assert not old.closed.is_set()
    old.release.set()
    current = await selection
    assert current is not old and current.auth_available
    await asyncio.wait_for(old.closed.wait(), timeout=2)
    assert not registry._auth_retry_at
    await registry.aclose()


@pytest.mark.asyncio
async def test_shutdown_waits_for_initialization_and_disposes_result(registry):
    FakeService.init_release = asyncio.Event()
    FakeService.init_entered = asyncio.Event()
    selection = asyncio.create_task(registry.get("council-a"))
    await FakeService.init_entered.wait()
    service = FakeService.instances[0]
    closing = asyncio.create_task(registry.aclose())
    await asyncio.sleep(0)
    assert not closing.done() and not service.closed.is_set()
    FakeService.init_release.set()
    with pytest.raises(RuntimeError, match="closed"):
        await selection
    await closing
    assert service.closed.is_set() and not registry._services


@pytest.mark.asyncio
async def test_failed_initialization_disposes_partial_service(registry, monkeypatch):
    closed = asyncio.Event()

    async def fail(self):
        raise ValueError("initialization failed")

    async def close(self):
        closed.set()

    monkeypatch.setattr(FakeService, "init_redis", fail)
    monkeypatch.setattr(FakeService, "aclose", close)
    with pytest.raises(ValueError, match="initialization failed"):
        await registry.get("council-a")
    await asyncio.wait_for(closed.wait(), 1)
    await registry.aclose()
    assert not registry._services and not registry._initializing


@pytest.mark.asyncio
async def test_failed_service_close_remains_owned_and_can_retry(registry, monkeypatch):
    failures = []

    async def close(self):
        if not failures:
            failures.append(True)
            raise RuntimeError("injected cleanup failure")
        self.closed.set()

    monkeypatch.setattr(FakeService, "aclose", close)
    service = await registry.get("council-a")
    with pytest.raises(RuntimeError, match="failed to close"):
        await registry.aclose()
    assert service in registry._retired and not service.closed.is_set()
    await registry.aclose()
    assert service.closed.is_set() and service not in registry._retired


def test_request_schemas_construct_for_v1_and_v2():
    # Keep direct import usage of AuthorizeInput / ProposeIntentInput tested.
    auth = AuthorizeInput(**_request_args(True))
    propose = ProposeIntentInput(**_request_args(False))
    assert auth.command == "pwd"
    assert propose.council_id == "council-a"
