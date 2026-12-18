# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in Relay 1.0 runtime regression with the published Response Cache plugin."""

import os
import subprocess
import tomllib

import pytest

if os.getenv("NOMOS_TEST_RELAY_RESPONSE_CACHE") != "1" or not os.getenv("NOMOS_TEST_RELAY_BIN"):
    pytest.skip("requires the released Relay CLI to install the signed cache plugin", allow_module_level=True)

import tomli_w
from nemo_relay import ToolExecutionInterceptOutcome, ToolExecutionResult, intercepts, plugin, tools
from test_host_approval import ARGS, TOOL, config, proof

from nemo_relay_nomos.plugin import EXECUTION_PRIORITY


async def test_real_tool_cache_cannot_skip_host_approval_validation(setup, tmp_path, monkeypatch):
    xdg = tmp_path / "xdg"
    registry = xdg / "nemo-relay" / "plugins.toml"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("NEMO_RELAY_TEST_SKIP_IMPLICIT_CONFIG", "1")
    result = subprocess.run(
        [
            os.environ["NOMOS_TEST_RELAY_BIN"],
            "plugins",
            "install",
            "github:NVIDIA/NeMo-Relay-Plugins@response-cache-plugin-1.0.0",
            "--user",
            "--no-enable",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    document = tomllib.loads(registry.read_text())
    (cache,) = document["plugins"]["dynamic"]
    cache["config"] = {
        "ttl_seconds": 60,
        "namespace": "host-approval-regression",
        "backend": {"kind": "in_memory"},
        "tools": {"enabled": True, "overrides": {TOOL: {"cacheable": True}}},
    }
    registry.write_text(tomli_w.dumps(document))
    enabled = subprocess.run(
        [
            os.environ["NOMOS_TEST_RELAY_BIN"],
            "--plugin-config-path",
            str(registry),
            "plugins",
            "enable",
            "nvidia.response_cache",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert enabled.returncode == 0, enabled.stderr
    worker, council, _, _ = setup(config=config())
    activation = await plugin.initialize(plugin.PluginConfig(), str(registry))
    business_calls = []

    class Continuation:
        def __init__(self, next_call):
            self.next_call = next_call

        async def call(self, arguments):
            return await self.next_call(arguments)

    async def govern(context, next_call):
        result = await worker.h3(context, Continuation(next_call))
        return ToolExecutionInterceptOutcome(result.result, annotation=result.annotation)

    async def business(arguments):
        business_calls.append(arguments)
        return ToolExecutionResult({"success": True, "data": "synthetic"})

    intercepts.register_tool_execution("host-approval-regression", EXECUTION_PRIORITY, govern)
    try:
        first = await tools.execute(TOOL, ARGS, business, execution_context=proof())
        assert first.result["status"] == "continuation_returned"
        assert first.result["execution_status"] == "unverified"
        # Schema-valid but untrusted context must reach Nomos before the cache.
        # A cached business result must not skip the component's trust checks.
        second = await tools.execute(
            TOOL, ARGS, business, execution_context=proof(source="untrusted.application")
        )
        assert second.result["status"] == "host_approval_untrusted"
        assert second.result["execution_status"] == "not_executed"
        # Relay preserves opaque data; the Nomos-owned claim schema must reject
        # the obsolete approval discriminator before policy inspection or a
        # cached business result can reuse the earlier affirmative assertion.
        third = await tools.execute(TOOL, ARGS, business, execution_context=proof(decision="denied"))
        assert third.result["status"] == "host_approval_invalid"
        assert third.result["execution_status"] == "not_executed"
        assert business_calls == [ARGS] and not council.calls
        assert not council.policy_calls
        assert len(council.host_approval_calls) == 1
        assert "host_approval" in council.host_approval_calls[0]
        assert first.result["writ_id"]
    finally:
        intercepts.deregister_tool_execution("host-approval-regression")
        await activation.close()
