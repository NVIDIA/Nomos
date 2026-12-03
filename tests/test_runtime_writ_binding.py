# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Admitted runtime facts are signed without changing context-free writs."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.writ_factory import WritFactory
from nomos.config.settings import CouncilSettings
from nomos.level_0.crypto.signing import KeyPair
from nomos.level_0.types import CouncilMember, Intent
from nomos.level_0.types.runtime_context import ToolRuntimeContext
from nomos.level_0.types.tool_call import ToolCallRequest
from nomos.level_0.types.writ import ToolCallWrit, ToolCallWritPayload, WritOfExecution
from nomos.llm.council_agent import IntentEvaluation
from nomos.nat.functions import AuthorizeInput, CouncilService
from nomos.system_one.router import FastPathResult


def _runtime():
    return {
        "version": 1,
        "source": "example.application",
        "runtime": {
            "working_directory": "/host/project",
            "workspace_mappings": [
                {"logical_root": "/workspace/project", "execution_root": "/host/project"}
            ],
        },
    }


def _intent(*, admitted=True, raw_context=False):
    request = ToolCallRequest(
        tool_name="files.run",
        arguments={
            "script": "mkdir reports",
            **({"runtime_context": _runtime()} if raw_context else {}),
        },
        subject="example-user",
        **({"runtime_context": _runtime()} if raw_context else {}),
    )
    intent = Intent.create(
        agent_id="example-agent",
        description="Create the requested reports directory",
        target_resource="/workspace/project/reports",
        command_type="api",
        operation=request.to_operation(),
    )
    intent._tool_review_material = request
    if admitted:
        intent._trusted_runtime_context = ToolRuntimeContext.model_validate(_runtime())
    return intent


async def _mint(factory, intent):
    return await factory.mint_writ(
        intent=intent,
        target_agent_id="example-agent",
        threshold_used="unanimous",
        member_votes=[],
        chairman_risk_level="medium",
    )


def _old_payload():
    """The complete pre-runtime v2 payload, including its existing defaults."""
    return {
        "writ_version": 2,
        "writ_id": "writ-example",
        "intent_hash": "a" * 64,
        "operation": _intent(admitted=False).operation.model_dump(mode="json"),
        "target_agent_id": "example-agent",
        "issued_at": 1000.0,
        "expires_at": 1120.0,
        "max_executions": 1,
        "nonce": "b" * 64,
        "council_id": "test",
        "threshold_used": "unanimous",
        "chairman_risk_level": "medium",
        "ledger_entry_hash": "",
    }


def test_context_free_payload_preserves_preexisting_serialized_shape_and_bytes():
    old = _old_payload()
    payload = ToolCallWritPayload.model_validate(old)
    assert payload.runtime_context is None
    assert payload.model_dump(mode="json") == old
    assert (
        payload.canonical_bytes() == json.dumps(old, sort_keys=True, separators=(",", ":")).encode()
    )
    assert ToolCallWrit.from_payload(payload).signed_bytes() == payload.canonical_bytes()


def test_explicit_null_runtime_is_rejected_instead_of_mimicking_omission():
    with pytest.raises(ValidationError, match="omitted rather than null"):
        ToolCallWritPayload.model_validate({**_old_payload(), "runtime_context": None})


@pytest.mark.asyncio
async def test_raw_request_and_business_arguments_cannot_supply_signed_runtime_context():
    key = KeyPair.generate()
    intent = _intent(admitted=False, raw_context=True)
    assert intent._tool_review_material.runtime_context is not None
    writ = await _mint(WritFactory(council_key_pair=key, council_id="test"), intent)
    assert isinstance(writ, ToolCallWrit)
    assert "runtime_context" not in json.loads(writ.signed_bytes())
    assert writ.verify(key.public_key)


@pytest.mark.asyncio
async def test_admitted_runtime_is_signed_as_sibling_of_unchanged_operation():
    key = KeyPair.generate()
    intent = _intent()
    writ = await _mint(WritFactory(council_key_pair=key, council_id="test"), intent)
    assert isinstance(writ, ToolCallWrit)
    assert writ.verify(key.public_key)
    payload = json.loads(writ.signed_bytes())
    assert payload["runtime_context"] == _runtime()
    assert payload["operation"] == intent.operation.model_dump(mode="json")
    assert "runtime_context" not in payload["operation"]
    assert writ.payload().runtime_context.model_dump(mode="json") == _runtime()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["source", "working_directory", "logical_root", "execution_root"])
async def test_changing_any_signed_runtime_fact_invalidates_signature(field):
    key = KeyPair.generate()
    writ = await _mint(WritFactory(council_key_pair=key, council_id="test"), _intent())
    assert isinstance(writ, ToolCallWrit)
    payload = json.loads(writ.signed_bytes())
    runtime = payload["runtime_context"]
    if field == "source":
        runtime[field] = "another.application"
    elif field == "working_directory":
        runtime["runtime"][field] = "/host/another-project"
    else:
        runtime["runtime"]["workspace_mappings"][0][field] = "/another-root"
    tampered = writ.model_copy(
        update={"payload_base64": base64.b64encode(json.dumps(payload).encode()).decode()}
    )
    assert not tampered.verify(key.public_key)


@pytest.mark.asyncio
async def test_mint_snapshots_mutable_runtime_before_async_signing():
    key = KeyPair.generate()
    intent = _intent()

    async def mutate_after_snapshot(signer, data):
        intent._trusted_runtime_context.runtime.workspace_mappings.clear()
        return signer.sign(data)

    writ = await _mint(
        WritFactory(council_key_pair=key, council_id="test", sign_async=mutate_after_snapshot),
        intent,
    )
    assert isinstance(writ, ToolCallWrit)
    assert intent._trusted_runtime_context.runtime.workspace_mappings == []
    assert writ.payload().runtime_context.model_dump(mode="json") == _runtime()
    assert writ.verify(key.public_key)
    decoded = writ.payload()
    decoded.runtime_context.runtime.workspace_mappings.clear()
    assert writ.payload().runtime_context.model_dump(mode="json") == _runtime()
    assert writ.verify(key.public_key)


@pytest.mark.asyncio
async def test_invalid_mutated_runtime_is_rejected_before_signing():
    key = KeyPair.generate()
    intent = _intent()
    mappings = intent._trusted_runtime_context.runtime.workspace_mappings
    mappings.append(mappings[0])
    sign = AsyncMock()
    with pytest.raises(ValidationError, match="duplicate or overlap"):
        await _mint(WritFactory(council_key_pair=key, sign_async=sign), intent)
    sign.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("admitted", [False, True])
async def test_durable_payload_preserves_signed_context_presence(admitted):
    key = KeyPair.generate()
    store = SimpleNamespace(store_writ=AsyncMock(), store_intent=AsyncMock())
    writ = await _mint(
        WritFactory(council_key_pair=key, council_id="test", store=store),
        _intent(admitted=admitted),
    )
    stored = store.store_writ.call_args.args[1]
    assert stored == {**json.loads(writ.signed_bytes()), "signature": writ.signature}
    assert ("runtime_context" in stored) is admitted


@pytest.mark.asyncio
async def test_legacy_shell_writ_shape_and_signature_remain_unchanged():
    key = KeyPair.generate()
    intent = Intent.create(
        agent_id="example-agent",
        description="Print a diagnostic greeting",
        target_resource="/workspace/project",
        command="/bin/echo hello",
        working_directory="/workspace/project",
    )
    intent._trusted_runtime_context = ToolRuntimeContext.model_validate(_runtime())
    writ = await _mint(WritFactory(council_key_pair=key, council_id="test"), intent)
    assert isinstance(writ, WritOfExecution)
    assert writ.verify(key.public_key)
    assert "runtime_context" not in writ.model_dump(mode="json")
    assert json.loads(writ.canonical_bytes())["working_directory"] == "/workspace/project"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["council", "read_only_fast_path", "mutation_fast_path"])
async def test_each_authorization_route_signs_the_admitted_runtime(tmp_path, monkeypatch, route):
    service = CouncilService(
        CouncilSettings(
            council_id="test",
            require_auth=False,
            members=[],
            opa={"enabled": False},
            council_key_path=str(tmp_path / "keys"),
            runtime_context={
                "trusted_hosts": [
                    {
                        "agent_id": "example-agent",
                        "source": "example.application",
                        "tools": ["files.run"],
                    }
                ]
            },
        )
    )
    identity = AgentIdentity(
        agent_id="example-agent",
        display_name="Example host",
        permissions={"tool:write"},
        councils={"test"},
    )
    monkeypatch.setattr(
        service, "_resolve_pre_intent_agent", AsyncMock(return_value=(identity, None))
    )
    reviewed = []

    async def evaluate(intent):
        reviewed.append(intent)
        return IntentEvaluation(decision="approve", reasoning="Scoped synthetic operation")

    service._agents.append(
        SimpleNamespace(
            member_id="member",
            display_name="Member",
            provider_name="fixture",
            evaluate_intent=evaluate,
        )
    )
    service.council.register_council_member(
        CouncilMember(member_id="member", display_name="Member", public_key_hex="", weight=1)
    )
    if route != "council":

        async def return_model_stage(intent):
            # Exercise real authorization routing and minting without a model call.
            return intent, object()

        monkeypatch.setattr(service, "_run_pre_council_filter", return_model_stage)
        monkeypatch.setattr(
            service,
            "_evaluate_fast_path",
            AsyncMock(
                return_value=(
                    FastPathResult(enabled=route == "read_only_fast_path", eligible=True),
                    FastPathResult(enabled=route == "mutation_fast_path", eligible=True),
                )
            ),
        )
    result = await service.authorize(
        AuthorizeInput(
            agent_id="body-name-is-not-authentication",
            council_id="test",
            description="Create the requested reports directory",
            target_resource="/workspace/project/reports",
            justification="Requested by the user for this synthetic test",
            tool_call={
                "tool_name": "files.run",
                "subject": "example-user",
                "arguments": {"script": "mkdir reports"},
                "runtime_context": _runtime(),
            },
        )
    )
    assert result.status == "approved", result.error
    writ = WritFactory.deserialize_writ(result.writ)
    assert isinstance(writ, ToolCallWrit)
    assert writ.verify(service._active_signer().public_key_bytes())
    assert writ.payload().runtime_context.model_dump(mode="json") == _runtime()
    assert len(reviewed) == (1 if route == "council" else 0)
    assert writ.payload().target_agent_id == "example-agent"
    if route != "council":
        assert writ.payload().threshold_used == (
            "fast_path" if route == "read_only_fast_path" else "fast_path_mutation"
        )
