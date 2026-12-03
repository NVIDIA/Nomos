# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in real-core Writ signing and worker verification; no effects or network.

Set NOMOS_TEST_NOMOS_SOURCE to a matching core checkout and provide that core's
Python dependencies in the test environment. The integration's normal install
and offline unit suite do not depend on the core project, OPA or a Relay host.
"""

import base64
import json
import os
import sys
import time
from copy import deepcopy
from pathlib import Path

import pytest

source = os.environ.get("NOMOS_TEST_NOMOS_SOURCE")
if not source:
    pytest.skip("requires an explicitly selected matching Nomos core checkout", allow_module_level=True)
sys.path.insert(0, str(Path(source).resolve()))

from nomos.auth.writ_factory import WritFactory  # noqa: E402
from nomos.level_0.crypto.signing import KeyPair  # noqa: E402
from nomos.level_0.types import Intent  # noqa: E402
from nomos.level_0.types.runtime_context import ToolRuntimeContext  # noqa: E402
from nomos.level_0.types.tool_call import ToolCallRequest  # noqa: E402
from nomos.level_0.types.writ import ToolCallWrit  # noqa: E402

from nemo_relay_nomos.tool_call import StructuredToolCall  # noqa: E402
from nemo_relay_nomos.verify import EvidenceError, verify_tool_call_writ  # noqa: E402

FACTS = [
    {"working_directory": "/Users/example/project"},
    {
        "workspace_mappings": [
            {"logical_root": "/workspace/project", "execution_root": "/Users/example/project"}
        ]
    },
    {
        "working_directory": "/Users/example/project",
        "workspace_mappings": [
            {"logical_root": "/workspace/project", "execution_root": "/Users/example/project"}
        ],
    },
]


@pytest.mark.parametrize("facts", FACTS, ids=["cwd", "mappings", "both"])
@pytest.mark.parametrize("case", ["match", "mismatch", "unexpected", "tampered", "missing", "context-free"])
async def test_core_signed_wire_is_enforced_by_worker(facts, case):
    """Use the actual serializer and Ed25519 signer, not a duplicate test issuer."""
    key = KeyPair.generate()
    request = ToolCallRequest(
        tool_name="shell.run", arguments={"command": "echo synthetic"}, subject="example-user"
    )
    intent = Intent.create(
        agent_id="example-agent",
        description="Synthetic signature interoperability; no command execution",
        target_resource="project",
        operation=request.to_operation(),
    )
    expected = {"version": 1, "source": "example.application", "runtime": deepcopy(facts)}
    if case not in {"missing", "context-free"}:
        intent._trusted_runtime_context = ToolRuntimeContext.model_validate(expected)
    factory = WritFactory(council_key_pair=key, council_id="example-council")
    writ = await factory.mint_writ(
        intent=intent,
        target_agent_id="example-agent",
        threshold_used="unanimous",
        member_votes=[],
        chairman_risk_level="medium",
    )
    assert isinstance(writ, ToolCallWrit)
    # model_dump includes advisory members; only serialize_writ is the wire API.
    outer = json.loads(base64.b64decode(factory.serialize_writ(writ)))
    operation = StructuredToolCall.build(request.tool_name, request.arguments, request.subject).operation
    if case == "mismatch":
        expected["source"] = "different.application"
    elif case in {"unexpected", "context-free"}:
        expected = None
    elif case == "tampered":
        payload = json.loads(writ.signed_bytes())
        payload["runtime_context"]["source"] = "tampered.application"
        outer["payload_base64"] = base64.b64encode(json.dumps(payload).encode()).decode()
    expected_error = {
        "mismatch": "writ_runtime_context_mismatch",
        "unexpected": "writ_runtime_context_mismatch",
        "tampered": "invalid_signature",
        "missing": "writ_runtime_context_mismatch",
    }.get(case)
    trust = {"valid_until": time.time() + 3600, "council_public_key_hex": key.public_key.hex()}
    kwargs = {
        "agent_id": "example-agent",
        "council_id": "example-council",
        "operation": operation,
        "writ_id": writ.writ_id,
        "runtime_context": expected,
        "dispatch": True,
    }
    if expected_error:
        with pytest.raises(EvidenceError, match=expected_error):
            verify_tool_call_writ(outer, trust, **kwargs)
    else:
        verified = verify_tool_call_writ(outer, trust, **kwargs)
        assert verified["writ_id"] == writ.writ_id
        assert verified["operation"] == operation
