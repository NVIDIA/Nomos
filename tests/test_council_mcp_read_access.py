# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authorization and ownership at the registered Council read-tool boundary."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from mcp import types
from mcp.server.lowlevel import Server

from nomos.auth.authenticator import AgentIdentity
from nomos.config.settings import CouncilSettings, OPAConfig, load_council_catalog
from nomos.level_0.types import Intent
from nomos.level_4.council.workflow import IntentWorkflow, WorkflowState
from nomos.mcp_server import tools as mcp_tools
from nomos.service.council_service import CouncilService, request_agent_token
from nomos.service.registry import CouncilRegistry
from nomos.store.redis_store import RedisStore
from tests.test_council_registry import _write_catalog

COUNCIL_ID = "council-a"
READER = "alice"
OTHER_OWNER = "bob"
AGENT_TOKEN = "fixture-agent-token"
OUTSIDER_TOKEN = "fixture-outsider-token"


@pytest_asyncio.fixture
async def registered_reads(tmp_path, monkeypatch):
    service = CouncilService(
        CouncilSettings(
            council_id=COUNCIL_ID,
            require_auth=False,
            require_council_membership=False,
            council_key_path=str(tmp_path / "keys"),
            llm_backends={},
            members=[],
            opa=OPAConfig(enabled=False),
        )
    )
    identities = {
        AGENT_TOKEN: AgentIdentity(
            agent_id=READER, display_name="Alice", permissions=set(), councils={COUNCIL_ID}
        ),
        OUTSIDER_TOKEN: AgentIdentity(
            agent_id=OTHER_OWNER, display_name="Bob", permissions=set(), councils={"council-b"}
        ),
    }
    service._authenticator = SimpleNamespace(authenticate=AsyncMock(side_effect=identities.get))
    catalog_path = str(_write_catalog(tmp_path))
    registry = CouncilRegistry(load_council_catalog(catalog_path))
    monkeypatch.setattr(registry, "get", AsyncMock(return_value=service))
    monkeypatch.setattr(mcp_tools, "get_registry", AsyncMock(return_value=registry))
    server = Server("council-read-test")
    mcp_tools.register_server_handlers(server, config_file=catalog_path)

    async def call(name: str, arguments: dict[str, Any], *, bearer: str = "") -> str:
        binding = request_agent_token.set(bearer)
        try:
            return await dispatch(name, arguments)
        finally:
            request_agent_token.reset(binding)

    async def dispatch(name: str, arguments: dict[str, Any]) -> str:
        handler = server.request_handlers[types.CallToolRequest]
        response = await handler(
            types.CallToolRequest(
                params=types.CallToolRequestParams(name=name, arguments=arguments)
            )
        )
        assert not response.root.isError, response.root.content
        return response.root.content[0].text

    try:
        yield service, call
    finally:
        await registry.aclose()
        await service.aclose()


def _pending(agent_id):
    return IntentWorkflow(
        intent=Intent.create(
            agent_id=agent_id,
            action_type="system.noop",
            description="A synthetic workflow awaiting review",
            target_resource="fixture-resource",
            justification="Read ownership fixture",
        ),
        state=WorkflowState.AWAITING_APPROVAL,
        submitted_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_catalog_read_and_runtime_readiness_are_separate(registered_reads, monkeypatch):
    service, call = registered_reads
    monkeypatch.setenv("COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ", "false")
    monkeypatch.setenv("COUNCIL_MANAGEMENT_TOKEN", "fixture-management-token")
    query = {"council_id": COUNCIL_ID, "management_token": "fixture-management-token"}

    catalog = json.loads(await call("council_show_council", query))
    assert catalog["success"] and catalog["council"] is not None
    assert "loaded_runtime_identity" not in catalog
    mcp_tools.get_registry.assert_not_awaited()

    for token in ("", "wrong-token", "wrong-✓"):
        refused = json.loads(
            await call("council_runtime_readiness", {**query, "management_token": token})
        )
        assert refused["success"] is False
        assert refused["loaded_runtime_identity"] is None
    mcp_tools.get_registry.assert_not_awaited()

    ready = json.loads(await call("council_runtime_readiness", query))
    assert ready["success"] is True
    assert ready["loaded_runtime_identity"] == service.loaded_runtime_identity.model_dump()
    assert "council" not in ready
    mcp_tools.get_registry.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_readiness_allows_configured_reads_and_hides_catalog(
    registered_reads, monkeypatch
):
    service, call = registered_reads
    monkeypatch.setenv("COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ", "true")
    ready = json.loads(await call("council_runtime_readiness", {"council_id": COUNCIL_ID}))
    assert ready["success"] is True
    assert ready["loaded_runtime_identity"] == service.loaded_runtime_identity.model_dump()

    registry = mcp_tools.get_registry.return_value
    registry.get.side_effect = ValueError("Unknown council_id. Known councils: private-catalog")
    missing = json.loads(await call("council_runtime_readiness", {"council_id": "missing"}))
    assert missing["success"] is False
    assert missing["loaded_runtime_identity"] is None
    assert missing["error"] == "Selected Council is unavailable"
    assert "private-catalog" not in json.dumps(missing)


@pytest.mark.asyncio
@pytest.mark.parametrize(("require_auth", "bearer"), [(True, ""), (False, AGENT_TOKEN)])
async def test_readiness_observes_background_redis_recovery(
    registered_reads, tmp_path, monkeypatch, require_auth, bearer
):
    _, call = registered_reads
    monkeypatch.setenv("COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ", "true")
    monkeypatch.setenv("COUNCIL_MANAGEMENT_TOKEN", "fixture-management-token")
    catalog = load_council_catalog(str(_write_catalog(tmp_path)))
    catalog.get("council-b").require_auth = require_auth
    catalog.get("council-b").council_key_path = str(tmp_path / "b")
    registry = CouncilRegistry(catalog)
    monkeypatch.setattr(mcp_tools, "get_registry", AsyncMock(return_value=registry))
    offline = Mock(spec=RedisStore)
    offline.health_check.return_value = False
    recovered = Mock(spec=RedisStore)
    recovered.health_check.return_value = True
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_connect():
        started.set()
        await release.wait()

    recovered.connect.side_effect = slow_connect
    monkeypatch.setattr(
        "nomos.service.council_service.RedisStore", Mock(side_effect=[offline, recovered])
    )
    monkeypatch.setattr(CouncilService, "start_workflow_maintenance", Mock())
    query = {"council_id": "council-b"}
    try:
        failed = json.loads(await call("council_runtime_readiness", query, bearer=bearer))
        assert failed["success"] is False
        assert failed["loaded_runtime_identity"] is None
        offline.close.assert_awaited_once()
        await asyncio.wait_for(started.wait(), timeout=5)
        blocked = json.loads(
            await asyncio.wait_for(
                call("council_runtime_readiness", query, bearer=bearer), timeout=2
            )
        )
        assert blocked == failed
        key = json.loads(await call("council_get_public_key", query, bearer=bearer))
        assert key["public_key_hex"]
        managed = {**query, "management_token": "fixture-management-token"}
        assert json.loads(await call("council_runtime_readiness", managed, bearer=bearer)) == failed
        recovered.connect.assert_awaited_once()
        service = await registry.get("council-b")
        release.set()
        await asyncio.wait_for(service._auth_recovery, timeout=5)
        ready = json.loads(await call("council_runtime_readiness", managed, bearer=bearer))
        assert ready["success"] is True
        assert json.loads(await call("council_runtime_readiness", query, bearer=bearer)) == ready
        async with registry.request_scope():
            service = await registry.get("council-b")
            assert service.auth_available
            assert ready["loaded_runtime_identity"] == service.loaded_runtime_identity.model_dump()
    finally:
        await registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "unrecognized-agent", OUTSIDER_TOKEN])
@pytest.mark.parametrize("operation", ["status", "pending"])
async def test_registered_scoped_reads_require_authentication_and_membership(
    registered_reads, token, operation
):
    service, call = registered_reads
    owned = _pending(READER)
    service.council._workflows[owned.intent_id] = owned
    if operation == "status":
        tool = "council_check_status"
        request_fields: dict[str, Any] = {"intent_id": owned.intent_id}
    else:
        tool = "council_pending_approvals"
        request_fields = {}
    request_fields["auth_token"] = AGENT_TOKEN  # Body credentials cannot grant access.

    result = json.loads(
        await call(tool, {"council_id": COUNCIL_ID, **request_fields}, bearer=token or "")
    )

    assert result["error"], f"{operation} accepted credential {token!r}"
    if operation == "status":
        assert result["found"] is False
    else:
        assert result["count"] == 0


@pytest.mark.asyncio
async def test_registered_status_uses_authenticated_owner_and_hides_foreign_existence(
    registered_reads,
):
    service, call = registered_reads
    own, foreign = _pending(READER), _pending(OTHER_OWNER)
    service.council._workflows.update({own.intent_id: own, foreign.intent_id: foreign})
    absent_id = "intent-does-not-exist"

    async def lookup(intent_id):
        return json.loads(
            await call(
                "council_check_status",
                {
                    "council_id": COUNCIL_ID,
                    "auth_token": OUTSIDER_TOKEN,
                    "agent_id": OTHER_OWNER,
                    "intent_id": intent_id,
                },
                bearer=AGENT_TOKEN,
            )
        )

    owned = await lookup(own.intent_id)
    hidden = await lookup(foreign.intent_id)
    absent = await lookup(absent_id)

    assert owned["found"] is True and owned["intent_id"] == own.intent_id
    assert hidden.pop("intent_id") == foreign.intent_id
    assert absent.pop("intent_id") == absent_id
    assert hidden == absent and hidden["found"] is False


@pytest.mark.asyncio
async def test_petition_only_owner_can_poll_existing_intent_after_enrollment(registered_reads):
    service, call = registered_reads
    intent = _pending(OTHER_OWNER)
    service.council._workflows[intent.intent_id] = intent
    owner, error = await service._resolve_request_agent(OTHER_OWNER, OUTSIDER_TOKEN)
    assert owner is not None and error is None
    query = {"council_id": COUNCIL_ID, "intent_id": intent.intent_id}

    before = json.loads(await call("council_check_status", query, bearer=OUTSIDER_TOKEN))
    assert not before["found"] and before["error"]
    owner.councils.add(COUNCIL_ID)
    after = json.loads(await call("council_check_status", query, bearer=OUTSIDER_TOKEN))
    assert after["found"] and after["intent_id"] == intent.intent_id


@pytest.mark.asyncio
async def test_registered_pending_filters_durable_before_limit_and_scopes_local_merge(
    registered_reads,
):
    service, call = registered_reads
    foreign_rows = [_pending(OTHER_OWNER) for _ in range(4)]
    remote_owned, local_owned, local_foreign = (
        _pending(READER),
        _pending(READER),
        _pending(OTHER_OWNER),
    )
    service.council._workflows.update(
        {local_owned.intent_id: local_owned, local_foreign.intent_id: local_foreign}
    )
    service._settings.max_pending_intents = 2

    def list_workflows(_states, *, limit, agent_id=None):
        # Foreign rows sort first. A broad limited read cannot recover Alice's
        # durable row by filtering its already-limited result in Python.
        ordered = [*foreign_rows, remote_owned]
        if agent_id is not None:
            ordered = [row for row in ordered if row.intent.agent_id == agent_id]
        return [row.to_durable_dict() for row in ordered[:limit]]

    async def read(operation, *args, **kwargs):
        return getattr(service._workflow_store, operation)(*args, **kwargs)

    service._workflow_store = SimpleNamespace(list_workflows_by_state=list_workflows)
    service._workflow_runtime.read = read
    response = await call(
        "council_pending_approvals",
        {"council_id": COUNCIL_ID, "auth_token": OUTSIDER_TOKEN, "agent_id": OTHER_OWNER},
        bearer=AGENT_TOKEN,
    )

    assert json.loads(response)["count"] == 2, response
    assert json.loads(response)["has_more"] is False
    assert remote_owned.intent_id in response
    assert local_owned.intent_id in response
    assert all(row.intent_id not in response for row in [*foreign_rows, local_foreign])


def test_postgres_pending_query_applies_owner_filter_before_limit():
    from tests.test_workflow_store_unit import _Cursor, _store

    def rows(sql, params):
        query = " ".join(str(sql).lower().split())
        if "from council_workflows" not in query:
            return _Cursor()
        # A foreign row sorts first. Only an owner-filtered SQL page can return
        # the owner's row with a limit of one.
        predicates, separator, _ = query.partition(" limit ")
        scoped = bool(separator) and "agent_id" in predicates and READER in (params or ())
        return _Cursor(rows=[[{"agent": READER if scoped else OTHER_OWNER}]])

    store, _ = _store(rows)
    pending = store.list_workflows_by_state(["awaiting_approval"], limit=1, agent_id=READER)
    assert pending == [{"agent": READER}]
