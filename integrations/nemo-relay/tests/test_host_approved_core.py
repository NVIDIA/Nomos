# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in actual Council mint -> worker verification -> harmless continuation.

This is an in-process cross-package contract test, not a remote transport, real
human approval UI or live model test. No shell or connector operation runs.
"""

import os
from unittest.mock import AsyncMock

import pytest
from support import DurableClaims, Next
from test_host_approval import (  # noqa: F401
    ARGS,
    SOURCE,
    TOOL,
    config,
    context,
    proof,
    sdk_with_execution_context,
)

if os.getenv("NOMOS_TEST_HOST_APPROVED_CORE") != "1":
    pytest.skip("requires the matching host-approved core source and dependencies", allow_module_level=True)

from nomos.auth.authenticator import AgentIdentity  # noqa: E402
from nomos.config.settings import CouncilSettings  # noqa: E402
from nomos.opa import OPAPolicyDecision  # noqa: E402
from nomos.service.council_service import CouncilService  # noqa: E402
from nomos.service.schemas import AuthorizeInput  # noqa: E402


class Policy:
    def __init__(self, decision):
        self.decision = decision

    async def aclose(self):
        pass

    async def evaluate(self, document):
        return OPAPolicyDecision(allow=self.decision == "allow", decision=self.decision)


class RecordedClaims(DurableClaims):
    def __init__(self, recover_reference):
        super().__init__()
        self.recover_reference = recover_reference
        self.intent_ids = {}

    async def claim_host_approval(self, key, intent_id):
        claimed = await super().claim_host_approval(key, intent_id)
        if claimed:
            self.intent_ids[key] = intent_id
        return claimed

    async def get_host_approval_intent_id(self, key):
        return self.intent_ids.get(key) if self.recover_reference else None


@pytest.mark.parametrize("verdict", ["allow", "requires_human_approval", "deny"])
@pytest.mark.parametrize("permitted", [False, True])
@pytest.mark.parametrize("runtime", [False, True])
@pytest.mark.parametrize("recover_reference", [False, True])
async def test_actual_signed_grant_is_required_for_continuation(
    setup, tmp_path, monkeypatch, verdict, permitted, runtime, recover_reference
):
    service = CouncilService(
        CouncilSettings(
            council_id="council",
            require_auth=False,
            members=[],
            llm_backends={},
            council_key_path=str(tmp_path / "keys"),
            opa={"enabled": True},
        )
    )
    identity = AgentIdentity(
        "agent",
        "Worker",
        {"tool:write"}
        | ({"host_approval:attest", "host_approval:attest_host_first"} if permitted else set())
        | ({"runtime_context:attest"} if runtime else set()),
        {"council"},
    )
    monkeypatch.setattr(service, "_resolve_pre_intent_agent", AsyncMock(return_value=(identity, None)))
    durable_store = RecordedClaims(recover_reference)
    service._durable_store = durable_store
    service._opa_client = Policy(verdict)

    class CouncilClient:
        async def authorize(self, **fields):
            request = AuthorizeInput(**fields)
            assert request.host_approval.source == SOURCE
            assert request.host_approval.approval_id == "ticket-42"
            result = await service.authorize(request)
            return result.model_dump(mode="json")

    cfg = config(**({"runtime_context": {"source": SOURCE, "tools": [TOOL]}} if runtime else {}))

    def host_context(call_id="provider-call"):
        ctx = context(assertion=proof(approval_id="ticket-42"), call_id=call_id)
        if runtime:
            ctx.execution_context["data"]["runtime_context"] = {
                "version": 1,
                "source": SOURCE,
                "tool_name": TOOL,
                "tool_call_id": call_id,
                "arguments": dict(ARGS),
                "runtime": {
                    "working_directory": "/Users/example/project",
                    "workspace_mappings": [
                        {
                            "logical_root": "/workspace/project",
                            "execution_root": "/Users/example/project",
                        }
                    ],
                },
            }
        return ctx

    cfg["trust"]["council_public_key_hex"] = service._key_manager.key_pair.public_key.hex()
    plugin, _, _, _ = setup(config=cfg, council=CouncilClient())
    nxt = Next(result={"created": "synthetic-marker"})
    try:
        result = await plugin.h3(host_context(), nxt)
        allowed = permitted and verdict != "deny"
        assert bool(nxt.calls) is allowed
        assert len(service._durable_store.writs) == int(allowed)
        if allowed:
            assert nxt.calls == [ARGS]
            assert result.result["execution_status"] == "unverified"
            assert result.result["writ_id"]
            # A fresh worker has no local approval journal, but Council still
            # rejects the same approval ID through the shared durable claim.
            fresh, _, _, _ = setup(config=cfg, council=CouncilClient())
            replay = Next()
            replay_result = await fresh.h3(host_context(), replay)
            assert not replay.calls
            assert replay_result.result["status"] == "host_approval_replayed"
            assert replay_result.result["execution_status"] == "not_executed"
            assert replay_result.result["prior_execution_status"] == "unknown"
            claims = durable_store.attempts
            assert claims[0][1] is True
            if recover_reference:
                assert replay_result.result["prior_decision_id"] == durable_store.intent_ids[claims[0][0]]
                # The Council can return the audit reference before trying another claim.
                assert len(claims) == 1
            else:
                assert "prior_decision_id" not in replay_result.result
                assert claims == [(claims[0][0], True), (claims[0][0], False)]
            assert (await fresh.h3(host_context(), replay)).result == replay_result.result
            assert not replay.calls
            assert len(service._durable_store.writs) == 1
    finally:
        await service.aclose()
