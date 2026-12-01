# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest
from support import Next, base_config
from test_langchain_result import continuation
from test_local_results import GUARDED, local_call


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
