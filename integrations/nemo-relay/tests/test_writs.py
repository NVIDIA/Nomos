# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import base64
import json

import pytest
from support import Next, base_config
from test_host_approval import config as host_approval_config
from test_host_approval import context as host_approval_context
from test_langchain_result import continuation
from test_local_results import GUARDED, local_call
from test_verify import ARGS, RUNTIME, runtime_call, runtime_config


@pytest.mark.parametrize("error", [False, True])
async def test_unsigned_local_writ_preserves_typed_tool_result_without_issuing_evidence(setup, error):
    config = base_config(guard=GUARDED)
    del config["signing_key"]
    plugin, council, *_ = setup(config=config)
    original = continuation(error=error)
    handler = Next(result=original)

    observed = await plugin.h3(local_call(plugin), handler)

    assert len(council.calls) == len(handler.calls) == 1
    assert observed.result["result"] == original["result"]
    assert observed.result["is_error"] is error
    receipt = json.loads(observed.result["content"])
    assert receipt["writ_id"]
    assert receipt["execution_status"] == ("failed" if error else "executed")
    assert receipt["error" if error else "output"] == original["content"]
    assert receipt["evidence_status"] == "unavailable" and "evidence_id" not in receipt
    assert plugin.store.db.execute("SELECT count(*) FROM records").fetchone()[0] == 0


async def test_valid_runtime_bound_call_uses_only_business_arguments(setup):
    plugin, council, _, _ = setup(config=runtime_config())
    nxt = Next(result="file contents")
    result = await plugin.h3(runtime_call(plugin), nxt)
    assert result.result["status"] == "executed"
    assert nxt.calls == [ARGS]
    outer = json.loads(base64.b64decode(council.last_writ["payload_base64"]))
    assert outer["runtime_context"] == RUNTIME


async def test_host_approved_writ_preserves_framework_result_without_certifying_execution(setup):
    plugin, _, *_ = setup(config=host_approval_config())
    proposal = host_approval_context(call_id="c1")
    original = continuation()
    next_ = Next(result=original)

    result = await plugin.h3(proposal, next_)

    assert result.result["result"] == original["result"]
    receipt = json.loads(result.result["content"])
    assert receipt["writ_id"]
    assert receipt["status"] == "continuation_returned"
    assert receipt["execution_status"] == "unverified"
    assert receipt["evidence_status"] == "unavailable"
    assert next_.calls == [proposal.args]
    assert plugin.store.db.execute("SELECT count(*) FROM records").fetchone()[0] == 0
