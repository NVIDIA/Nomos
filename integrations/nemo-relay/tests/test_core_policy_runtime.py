# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in real OPA + core service + released Relay continuation checks.

No model, live connector or shell command executes. The business callback only
records its arguments. The core service and OPA policy are the actual source
implementations, not duplicated decisions in a fake Council. Relay middleware
runs in process; this tier does not claim remote worker-protocol coverage.
"""

import asyncio
import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

if os.getenv("NOMOS_TEST_CORE_POLICY") != "1":
    pytest.skip("requires current Council source, OPA and published Relay", allow_module_level=True)

source = Path(os.environ["NOMOS_TEST_NOMOS_SOURCE"]).resolve()
sys.path.insert(0, str(source))

from nemo_relay import (  # noqa: E402
    ToolExecutionInterceptOutcome,
    ToolExecutionResult,
    intercepts,
    plugin,
    tools,
)
from nomos.auth.authenticator import AgentIdentity  # noqa: E402
from nomos.auth.writ_factory import WritFactory  # noqa: E402
from nomos.config.settings import CouncilSettings, OPAConfig  # noqa: E402
from nomos.service.council_service import CouncilService  # noqa: E402
from nomos.service.schemas import AuthorizeInput  # noqa: E402
from scripts.generate_dev_mtls_pki import generate  # noqa: E402
from support import DurableClaims, Next, base_config, call, turn  # noqa: E402

from nemo_relay_nomos.plugin import EXECUTION_PRIORITY  # noqa: E402

TOOL = "run_shell"


class ApprovalRequests(DurableClaims):
    """Keep approval requests in memory. Council storage tests cover PostgreSQL."""

    def __init__(self):
        super().__init__()
        self.requests = {}

    async def record_host_approval_request(self, request, expires_at):
        self.requests[request.decision_id] = request.binding

    async def host_approval_request_matches(self, request):
        return self.requests.get(request.decision_id) == request.binding

    async def get_host_approval_intent_id(self, key):
        return None

    async def claim_host_approval(self, key, intent_id, *, request=None):
        if request is not None and not await self.host_approval_request_matches(request):
            return False
        if not await super().claim_host_approval(key, intent_id):
            return False
        if request is not None:
            del self.requests[request.decision_id]
        return True


@pytest.fixture
async def core_policy(tmp_path, monkeypatch):
    """Run only isolated loopback OPA and an in-memory core service."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    pki = tmp_path / "pki"
    generate(pki)
    monkeypatch.setenv("COUNCIL_OPA_TLS_ENABLED", "true")
    monkeypatch.setenv("COUNCIL_OPA_TLS_CA_FILE", str(pki / "ca.crt"))
    output = (tmp_path / "opa.log").open("wb")
    process = subprocess.Popen(
        [
            os.environ["NOMOS_TEST_OPA_BIN"],
            "run",
            "--server",
            "--addr",
            f"127.0.0.1:{port}",
            "--tls-cert-file",
            str(pki / "opa.crt"),
            "--tls-private-key-file",
            str(pki / "opa.key"),
            "--log-level",
            "error",
            str(source / "policies/intent_filter.rego"),
        ],
        stdout=output,
        stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(100):
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                await writer.wait_closed()
                break
            except OSError:
                if process.poll() is not None:
                    pytest.fail("isolated OPA failed to start")
                await asyncio.sleep(0.05)
        else:
            pytest.fail("isolated OPA did not become ready")
        service = CouncilService(
            CouncilSettings(
                council_id="council",
                require_auth=False,
                llm_backends={},
                members=[],
                council_key_path=str(tmp_path / "keys"),
                opa=OPAConfig(
                    enabled=True,
                    policy_id="local-bash",
                    forward_tool_arguments=True,
                    shell_command_arguments={TOOL: "command"},
                    url=f"https://127.0.0.1:{port}",
                ),
            )
        )

        identity = AgentIdentity(
            "agent",
            "Fixture worker",
            {"tool:write", "host_approval:attest", "host_approval:attest_host_first"},
            {"council"},
        )
        monkeypatch.setattr(service, "_resolve_pre_intent_agent", AsyncMock(return_value=(identity, None)))
        service._durable_store = DurableClaims()

        async def unexpected(*args, **kwargs):
            pytest.fail("Policy-only and non-allowing policy decisions must not run model review")

        monkeypatch.setattr(service, "_run_code_review", unexpected)
        try:
            yield service
        finally:
            await service.aclose()
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        output.close()


class CoreCouncil:
    """Adapt the real core service's typed API to the worker's transport protocol."""

    def __init__(self, service):
        self.service = service
        self.calls = []
        self.replies = []

    async def authorize(self, **fields):
        self.calls.append(fields)
        reply = (await self.service.authorize(AuthorizeInput.model_validate(fields))).model_dump(mode="json")
        self.replies.append(reply)
        return reply


@pytest.mark.parametrize(
    "command,expected",
    [
        ("rm note.txt", "requires_human_approval"),
        ("rm -rf *", "denied"),
        ("sudo /bin/echo hello", "denied"),
    ],
)
async def test_real_core_policy_routes_ordinary_proposal_without_effect(
    setup, core_policy, command, expected
):
    council = CoreCouncil(core_policy)
    worker, _, _, _ = setup(
        council=council,
        config=base_config(
            guard={"include": [TOOL]},
            tools={TOOL: {"executor": "local"}},
            # This fixture has no executor trust registry. Exercise real policy
            # without submitting a signed request observation.
            council_context={"include_user_request": False},
        ),
    )
    origin = turn(worker)

    class NoEffect:
        async def call(self, arguments):
            pytest.fail("non-allowing policy must not call the continuation")

    result = await worker.h3(call(name=TOOL, turn=origin, command=command), NoEffect())
    assert result.result["status"] == expected, result.result.get("message")
    assert result.result["execution_status"] == "not_executed"
    assert len(council.calls) == 1 and not council.calls[0].get("policy_only")


@pytest.mark.parametrize(
    "command,expected,nomos_first",
    [
        pytest.param("/bin/echo hello", "continuation_returned", False, id="host-first-allow"),
        pytest.param("rm note.txt", "continuation_returned", False, id="host-first-ask"),
        pytest.param("rm -rf *", "denied", False, id="host-first-deny"),
        pytest.param("rm note.txt", "continuation_returned", True, id="nomos-first"),
    ],
)
async def test_real_relay_context_and_core_policy_recheck_on_approved_replay(
    setup,
    core_policy,
    tmp_path,
    monkeypatch,
    command,
    expected,
    nomos_first,
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("NEMO_RELAY_TEST_SKIP_IMPLICIT_CONFIG", "1")
    registry = tmp_path / "plugins.toml"
    registry.write_text("version = 1\n")
    council = CoreCouncil(core_policy)
    config = base_config(
        guard={"include": [TOOL]},
        tools={TOOL: {"executor": "local"}},
        host_approval={"source": "example.application", "tools": [TOOL]},
        # The initial review uses the fixture's native turn and no executor registry.
        council_context={"include_user_request": False},
    )
    config["trust"]["council_public_key_hex"] = core_policy._key_manager.key_pair.public_key.hex()
    config["connection"]["mcp_url"] = "https://council.example/mcp"
    worker, _, _, _ = setup(council=council, config=config)
    activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
    effects = []
    arguments = {"command": command, "cwd": "/workspace/project"}

    class Continuation:
        def __init__(self, next_call):
            self.next_call = next_call

        async def call(self, actual):
            return await self.next_call(actual)

    async def govern(context, next_call):
        result = await worker.h3(context, Continuation(next_call))
        return ToolExecutionInterceptOutcome(result.result, annotation=result.annotation)

    async def business(actual):
        effects.append(actual)
        return ToolExecutionResult({"success": True, "data": "synthetic effect only"})

    async def replay(approval_id, **provenance):
        return await tools.execute(
            TOOL,
            arguments,
            business,
            execution_context={
                "data": {
                    "host_approval": {
                        "version": 2,
                        "source": "example.application",
                        "approval_id": approval_id,
                        "tool_name": TOOL,
                        "approved_arguments": arguments,
                        **provenance,
                    }
                }
            },
        )

    intercepts.register_tool_execution("core-policy-runtime", EXECUTION_PRIORITY, govern)
    try:
        if nomos_first:
            store = ApprovalRequests()
            core_policy._durable_store = store
            # Enable the Council path that records pending requests. Backend
            # durability is outside this in-process Relay contract test.
            monkeypatch.setattr(core_policy._settings.storage, "host_approval_claims", "enabled")
            monkeypatch.setattr(
                core_policy,
                "_resolve_pre_intent_agent",
                AsyncMock(
                    return_value=(
                        AgentIdentity(
                            "agent", "Fixture worker", {"tool:write", "host_approval:attest"}, {"council"}
                        ),
                        None,
                    )
                ),
            )
            unopened = Next()
            original = await worker.h3(call(name=TOOL, turn=turn(worker), **arguments), unopened)
            assert original.result["status"] == "requires_human_approval", original.result
            decision_id = original.result["policy"]["decision_id"]
            assert decision_id == council.replies[0]["decision_id"]
            assert set(store.requests) == {decision_id}
            assert not unopened.calls and not store.writs

            wrong_id = await replay(
                "wrong-review", origin="nomos_review", approval_request_id="unrelated-review"
            )
            assert wrong_id.result["status"] == "denied", wrong_id.result
            assert wrong_id.result["execution_status"] == "not_executed"
            assert council.replies[-1]["error_code"] == "host_approval_request_invalid"
            assert not effects and not store.writs

            result = await replay(
                "test-approved-operation", origin="nomos_review", approval_request_id=decision_id
            )
            assert len(council.calls) == 3
            assert council.calls[-1]["host_approval"]["approval_request_id"] == decision_id
            assert not store.requests
            writ = WritFactory.deserialize_writ(council.replies[-1]["writ"])
            assert writ.verify(core_policy._key_manager.key_pair.public_key)
            basis = writ.payload().authorization_basis
            assert basis.origin == "nomos_review"
            assert basis.approval_request_id == decision_id
        else:
            result = await replay("test-approved-operation", origin="host_policy")
            assert len(council.calls) == 1
        assert result.result["status"] == expected, result.result
        assert effects == ([arguments] if expected == "continuation_returned" else [])
        assert "host_approval" in council.calls[-1]
        assert "policy_only" not in council.calls[-1]
        assert bool(result.result.get("writ_id")) == (expected == "continuation_returned")
        assert len(core_policy._durable_store.writs) == int(expected == "continuation_returned")
    finally:
        intercepts.deregister_tool_execution("core-policy-runtime")
        await activation.close()
