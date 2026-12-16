# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Approval context through a freshly installed, separate Python worker process.

The Relay runtime, CLI installer and worker SDK are real. Council responses and
business effects are local fixtures; this does not establish live model quality.
"""

import os
from copy import deepcopy

import pytest

if not os.getenv("NOMOS_TEST_RELAY_BIN"):
    pytest.skip("requires the matching published Relay CLI", allow_module_level=True)

from nemo_relay import ToolExecutionInterceptOutcome, ToolExecutionResult, intercepts, plugin, tools
from support import base_config
from test_installed_worker import Services, install, loopback_certificate

from nemo_relay_nomos.plugin import EXECUTION_PRIORITY

pytestmark = pytest.mark.installed


@pytest.mark.parametrize(
    "trust_certificate,origin",
    [
        pytest.param(True, {"origin": "host_policy"}, id="host-first"),
        pytest.param(
            True, {"origin": "nomos_review", "approval_request_id": "intent-original"}, id="review-bound"
        ),
        pytest.param(False, {"origin": "host_policy"}, id="untrusted-tls"),
    ],
)
async def test_installed_worker_preserves_approval_context_and_current_policy(
    tmp_path, monkeypatch, trust_certificate, origin
):
    """Carry exact approval/runtime assertions without a model snapshot or intent."""
    name = "read_file"
    arguments = {"path": "/host/project/note.txt"}
    runtime = {
        "working_directory": "/host/project",
        "workspace_mappings": [
            {"logical_root": "/workspace/project", "execution_root": "/host/project"},
        ],
    }
    config = base_config(
        guard={"include": [name]},
        tools={name: {"executor": "local"}},
        host_approval={"source": "example.application", "tools": [name]},
        runtime_context={"source": "example.application", "tools": [name]},
    )
    tls = loopback_certificate(tmp_path)
    if trust_certificate:
        monkeypatch.setenv("SSL_CERT_FILE", str(tls[0]))
    else:
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    async with Services(tls=tls) as services:
        config["connection"].update(mcp_url=services.url + "/mcp", executor_url=services.url)
        registry = install(tmp_path, config, monkeypatch)
        activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
        calls = []
        downstream_refusal = {"status": "denied", "message": "Blocked by a subsequent interceptor"}
        block_downstream = False

        async def downstream(context, next_call):
            calls.append("downstream")
            if block_downstream:
                return ToolExecutionInterceptOutcome(downstream_refusal)
            result = await next_call(context.args)
            return ToolExecutionInterceptOutcome(result.result, annotation=result.annotation)

        async def business(actual):
            assert actual == arguments
            calls.append("business")
            return ToolExecutionResult({"content": "synthetic file"})

        def proof(identity, actual, runtime_changes=None, **changes):
            assertion = {
                "version": 2,
                "source": "example.application",
                "approval_id": identity,
                "tool_name": name,
                "approved_arguments": deepcopy(arguments),
                **origin,
                **changes,
            }
            facts = {
                "version": 1,
                "source": "example.application",
                "tool_name": name,
                "tool_call_id": "call-" + identity,
                "arguments": deepcopy(actual),
                "runtime": deepcopy(runtime),
                **(runtime_changes or {}),
            }
            return {"data": {"host_approval": assertion, "runtime_context": facts}}

        async def execute(identity, *, actual=None, runtime_changes=None, **changes):
            actual = arguments if actual is None else actual
            return await tools.execute(
                name,
                actual,
                business,
                tool_call_id="call-" + identity,
                execution_context=proof(identity, actual, runtime_changes, **changes),
            )

        intercepts.register_tool_execution("after-approval", EXECUTION_PRIORITY + 1, downstream)
        try:
            allowed = await execute("approved-1")
            if not trust_certificate:
                assert allowed.result["status"] == "policy_unavailable", allowed.result
                assert allowed.result["execution_status"] == "not_executed"
                assert not calls and not services.council.host_approval_calls
                return
            assert allowed.result["status"] == "continuation_returned", allowed.result
            assert allowed.result["execution_status"] == "unverified"
            assert allowed.result["output"] == {"content": "synthetic file"}
            assert calls == ["downstream", "business"]
            assert services.council.host_approval_calls[0]["tool_call"]["arguments"] == arguments
            assert allowed.result["writ_id"]
            assert not services.council.policy_calls
            assert not services.council.calls  # The approval replay has its own authorization path.

            replay = await execute("approved-1")
            assert replay.result["status"] == "host_approval_replayed"
            for identity, changes, expected in [
                ("untrusted", {"source": "untrusted.application"}, "host_approval_untrusted"),
                ("old-proof", {"version": 1}, "host_approval_invalid"),
                ("malformed", {"version": 3}, "host_approval_invalid"),
                (
                    "changed",
                    {"actual": {"path": "/host/project/other.txt"}},
                    "host_approval_operation_mismatch",
                ),
            ]:
                refused = await execute(identity, **changes)
                assert refused.result["status"] == expected
                assert refused.result["execution_status"] == "not_executed"
            for identity, runtime_changes, expected in [
                (
                    "runtime-call",
                    {"tool_call_id": "another-call"},
                    "runtime_context_operation_mismatch",
                ),
                (
                    "runtime-arguments",
                    {"arguments": {"path": "/host/project/other.txt"}},
                    "runtime_context_operation_mismatch",
                ),
                (
                    "runtime-source",
                    {"source": "untrusted.application"},
                    "runtime_context_untrusted",
                ),
            ]:
                refused = await execute(identity, runtime_changes=runtime_changes)
                assert refused.result["status"] == expected
                assert refused.result["execution_status"] == "not_executed"
            assert calls == ["downstream", "business"]
            assert len(services.council.host_approval_calls) == 1

            services.council.host_approval_reply = {"status": "approved"}
            missing = await execute("missing-grant")
            assert missing.result["status"] == "policy_unavailable"
            assert missing.result["execution_status"] == "not_executed"
            assert calls == ["downstream", "business"]

            services.council.host_approval_reply = "approved"
            authorize = services.council.authorize

            async def sign_different_approval(**fields):
                assertion = fields["host_approval"]
                if assertion["approval_id"] == "mismatched-grant":
                    fields["host_approval"] = {**assertion, "approval_id": "different-approved-operation"}
                return await authorize(**fields)

            monkeypatch.setattr(services.council, "authorize", sign_different_approval)
            mismatch = await execute("mismatched-grant")
            assert mismatch.result["status"] == "writ_host_approval_mismatch"
            assert mismatch.result["execution_status"] == "not_executed"
            assert calls == ["downstream", "business"]

            services.council.host_approval_reply = {
                "status": "denied",
                "error": "Current policy forbids this operation",
            }
            denied = await execute("approved-3")
            assert denied.result["status"] == "denied"
            assert denied.result["execution_status"] == "not_executed"
            assert calls == ["downstream", "business"]
            assert len(services.council.host_approval_calls) == 4
            assert not services.council.policy_calls
            for call in services.council.host_approval_calls:
                assert not call["policy_only"]
                assert call["host_approval"]["operation"]["tool_name"] == name
                assert call["host_approval"]["version"] == 2
                assert {key: call["host_approval"][key] for key in origin} == origin
                submitted = call["tool_call"]
                assert submitted["arguments"] == arguments
                assert submitted["runtime_context"] == {
                    "version": 1,
                    "source": "example.application",
                    "runtime": runtime,
                }
                assert "runtime_context" not in submitted["arguments"]

            # Relay returns a normal middleware result even when the business callback never runs.
            services.council.host_approval_reply = "approved"
            block_downstream = True
            calls.clear()
            blocked = await execute("blocked-downstream")
            assert blocked.result["status"] == "continuation_returned"
            assert blocked.result["execution_status"] == "unverified"
            assert blocked.result["output"] == downstream_refusal
            assert calls == ["downstream"]

            replay = await execute("blocked-downstream")
            assert replay.result["status"] == "host_approval_replayed"
            assert replay.result["execution_status"] == "not_executed"
            assert replay.result["prior_execution_status"] == "unverified"
            assert calls == ["downstream"]
            assert len(services.council.host_approval_calls) == 5
        finally:
            intercepts.deregister_tool_execution("after-approval")
            await activation.close()
