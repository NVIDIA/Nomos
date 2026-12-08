# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authorization and ownership at the registered Council read-tool boundary."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

pytest.importorskip("nat", reason="nvidia-nat not installed")

from nomos.auth.authenticator import AgentIdentity
from nomos.config.settings import CouncilSettings, OPAConfig, load_council_catalog
from nomos.level_0.types import Intent
from nomos.level_4.council.workflow import IntentWorkflow, WorkflowState
from nomos.nat import plugin
from nomos.nat.functions import (
    CouncilService,
    IntentStatusInput,
    LedgerEntryInput,
    LedgerPageInput,
    PendingApprovalsInput,
)
from nomos.nat.registry import CouncilRegistry
from tests.test_council_registry import _write_catalog

COUNCIL_ID = "council-a"
READER = "alice"
OTHER_OWNER = "bob"
AGENT_TOKEN = "fixture-agent-token"
OUTSIDER_TOKEN = "fixture-outsider-token"
LEDGER_TOKEN = "fixture-ledger-reader"
GATEWAY_TOKEN = "fixture-gateway-token"
MANAGEMENT_TOKEN = "fixture-management-token"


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
    lookup = AsyncMock(return_value=service)
    monkeypatch.setattr(registry, "get", lookup)
    monkeypatch.setattr(plugin, "_get_registry", AsyncMock(return_value=registry))
    try:
        yield service, lookup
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
@pytest.mark.parametrize("token", [None, "unrecognized-agent", OUTSIDER_TOKEN])
@pytest.mark.parametrize("operation", ["status", "pending"])
async def test_registered_scoped_reads_require_authentication_and_membership(
    registered_reads, token, operation
):
    service, _ = registered_reads
    owned = _pending(READER)
    service.council._workflows[owned.intent_id] = owned
    if operation == "status":
        tool, config, model = (
            plugin.council_check_status,
            plugin.CheckStatusConfig,
            IntentStatusInput,
        )
        request_fields: dict[str, Any] = {"intent_id": owned.intent_id}
    else:
        tool = plugin.council_pending_approvals
        config, model = plugin.PendingApprovalsConfig, PendingApprovalsInput
        request_fields = {}
    if token is not None:
        request_fields["auth_token"] = token

    async with tool(config(), None) as call:
        result = json.loads(
            await call(model.model_validate({"council_id": COUNCIL_ID, **request_fields}))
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
    service, _ = registered_reads
    own, foreign = _pending(READER), _pending(OTHER_OWNER)
    service.council._workflows.update({own.intent_id: own, foreign.intent_id: foreign})
    absent_id = "intent-does-not-exist"

    async with plugin.council_check_status(plugin.CheckStatusConfig(), None) as call:

        async def lookup(intent_id):
            query = IntentStatusInput.model_validate(
                {
                    "council_id": COUNCIL_ID,
                    "auth_token": AGENT_TOKEN,
                    "agent_id": OTHER_OWNER,
                    "intent_id": intent_id,
                }
            )
            return json.loads(await call(query))

        owned = await lookup(own.intent_id)
        hidden = await lookup(foreign.intent_id)
        absent = await lookup(absent_id)

    assert owned["found"] is True and owned["intent_id"] == own.intent_id
    assert hidden.pop("intent_id") == foreign.intent_id
    assert absent.pop("intent_id") == absent_id
    assert hidden == absent and hidden["found"] is False


@pytest.mark.asyncio
async def test_petition_only_owner_can_poll_existing_intent_after_enrollment(registered_reads):
    service, _ = registered_reads
    intent = _pending(OTHER_OWNER)
    service.council._workflows[intent.intent_id] = intent
    owner, error = await service._resolve_request_agent(OTHER_OWNER, OUTSIDER_TOKEN)
    assert owner is not None and error is None
    query = IntentStatusInput(
        council_id=COUNCIL_ID, intent_id=intent.intent_id, auth_token=OUTSIDER_TOKEN
    )

    async with plugin.council_check_status(plugin.CheckStatusConfig(), None) as call:
        before = json.loads(await call(query))
        assert not before["found"] and before["error"]
        owner.councils.add(COUNCIL_ID)
        after = json.loads(await call(query))
        assert after["found"] and after["intent_id"] == intent.intent_id


@pytest.mark.asyncio
async def test_registered_pending_filters_durable_before_limit_and_scopes_local_merge(
    registered_reads,
):
    service, _ = registered_reads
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
    async with plugin.council_pending_approvals(plugin.PendingApprovalsConfig(), None) as call:
        response = await call(
            PendingApprovalsInput.model_validate(
                {"council_id": COUNCIL_ID, "auth_token": AGENT_TOKEN, "agent_id": OTHER_OWNER}
            )
        )

    assert json.loads(response)["count"] == 2, response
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "factory,config,model,method,fields",
    [
        (
            plugin.council_ledger_page,
            plugin.LedgerPageConfig,
            LedgerPageInput,
            "get_ledger_page",
            {"limit": 1},
        ),
        (
            plugin.council_ledger_get,
            plugin.LedgerEntryConfig,
            LedgerEntryInput,
            "get_ledger_entry",
            {"sequence": 0},
        ),
    ],
)
async def test_registered_ledger_requires_exact_dedicated_token_before_lookup(
    registered_reads, monkeypatch, factory, config, model, method, fields
):
    service, lookup = registered_reads
    monkeypatch.setenv("COUNCIL_MCP_PROXY_TOKEN", GATEWAY_TOKEN)
    monkeypatch.setenv("COUNCIL_MANAGEMENT_TOKEN", MANAGEMENT_TOKEN)
    monkeypatch.delenv("COUNCIL_LEDGER_READ_TOKEN", raising=False)
    original = '{ "fixture" : "ledger response" }'
    read = Mock(return_value=SimpleNamespace(model_dump_json=lambda: original))
    monkeypatch.setattr(service, method, read)

    request = {"council_id": COUNCIL_ID, **fields}
    async with factory(config(), None) as call:
        denied = await call(model.model_validate({**request, "ledger_read_token": LEDGER_TOKEN}))
        assert json.loads(denied)["error"], "an unconfigured reader accepted a token"
        lookup.assert_not_awaited()
        read.assert_not_called()

        monkeypatch.setenv("COUNCIL_LEDGER_READ_TOKEN", LEDGER_TOKEN)
        for token in (None, GATEWAY_TOKEN, AGENT_TOKEN, MANAGEMENT_TOKEN, LEDGER_TOKEN + " "):
            credential = {} if token is None else {"ledger_read_token": token}
            denied = await call(model.model_validate({**request, **credential}))
            assert json.loads(denied)["error"], f"{method} accepted alternate token {token!r}"
        lookup.assert_not_awaited()
        read.assert_not_called()

        result = await call(model.model_validate({**request, "ledger_read_token": LEDGER_TOKEN}))
        assert result == original
        lookup.assert_awaited_once()
        read.assert_called_once()
