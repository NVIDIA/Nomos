# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in actual Council mint -> worker verification -> harmless continuation.

This is an in-process cross-package contract test, not a remote transport, real
human approval UI or live model test. No shell or connector operation runs.
"""

import os
from unittest.mock import AsyncMock

import pytest
from support import Next
from test_host_approval import ARGS, SOURCE, TOOL, config, context, sdk_with_execution_context  # noqa: F401

if os.getenv("NOMOS_TEST_HOST_APPROVED_CORE") != "1":
    pytest.skip("requires the matching host-approved core source and dependencies", allow_module_level=True)

from nomos.auth.authenticator import AgentIdentity  # noqa: E402
from nomos.config.settings import CouncilSettings  # noqa: E402
from nomos.nat.functions import AuthorizeInput, CouncilService  # noqa: E402
from nomos.opa import OPAPolicyDecision  # noqa: E402


class DurableClaims:
    """Shared state double; actual backend atomicity is covered in core store tests."""

    def __init__(self):
        self.keys = set()
        self.attempts = []
        self.writs = {}

    async def claim_host_approval(self, key, intent_id):
        if key in self.keys:
            self.attempts.append((key, False))
            return False
        self.keys.add(key)
        self.attempts.append((key, True))
        return True

    async def close(self):
        pass

    async def store_writ(self, key, value):
        self.writs[key] = value

    async def store_intent(self, *args):
        pass


class Policy:
    def __init__(self, decision):
        self.decision = decision

    async def aclose(self):
        pass

    async def evaluate(self, document):
        return OPAPolicyDecision(allow=self.decision == "allow", decision=self.decision)


@pytest.mark.parametrize("verdict", ["allow", "requires_human_approval", "deny"])
@pytest.mark.parametrize("permitted", [False, True])
@pytest.mark.parametrize("runtime", [False, True])
async def test_actual_signed_grant_is_required_for_continuation(
    setup, tmp_path, monkeypatch, verdict, permitted, runtime
):
    service = CouncilService(
        CouncilSettings(
            council_id="council",
            require_auth=False,
            members=[],
            llm_backends={},
            council_key_path=str(tmp_path / "keys"),
            opa={"enabled": True},
            runtime_context={"trusted_hosts": [{"agent_id": "agent", "source": SOURCE, "tools": [TOOL]}]},
        )
    )
    identity = AgentIdentity(
        "agent", "Worker", {"tool:write"} | ({"host_approval:attest"} if permitted else set()), {"council"}
    )
    monkeypatch.setattr(service, "_resolve_pre_intent_agent", AsyncMock(return_value=(identity, None)))
    service._durable_store = DurableClaims()
    service._opa_client = Policy(verdict)

    class CouncilClient:
        async def authorize(self, **fields):
            result = await service.authorize(AuthorizeInput(**fields))
            return result.model_dump(mode="json")

    cfg = config(**({"runtime_context": {"source": SOURCE, "tools": [TOOL]}} if runtime else {}))

    def host_context(call_id="provider-call"):
        ctx = context(call_id=call_id)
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
            assert result.result["execution_status"] == "executed"
            assert result.result["writ_id"]
            # A fresh worker has no local approval journal, but Council still
            # rejects the same approval ID through the shared durable claim.
            fresh, _, _, _ = setup(config=cfg, council=CouncilClient())
            replay = Next()
            replay_result = await fresh.h3(host_context(), replay)
            assert not replay.calls
            assert replay_result.result["status"] == "policy_unavailable"
            claims = service._durable_store.attempts
            assert len(claims) == 2
            assert claims == [(claims[0][0], True), (claims[0][0], False)]
            assert len(service._durable_store.writs) == 1
    finally:
        await service.aclose()
