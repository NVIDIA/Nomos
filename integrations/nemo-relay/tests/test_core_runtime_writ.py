# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in real-core Writ signing and worker verification; no effects or network.

Set NOMOS_TEST_NOMOS_SOURCE to a matching core checkout and provide that core's
Python dependencies in the test environment. The integration's normal install
and offline unit suite do not depend on the core project, OPA or a Relay host.
"""

import base64
import hashlib
import json
import os
import secrets
import sys
import time
import tomllib
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from support import base_config

source = os.environ.get("NOMOS_TEST_NOMOS_SOURCE")
if not source:
    pytest.skip("requires an explicitly selected matching Nomos core checkout", allow_module_level=True)
sys.path.insert(0, str(Path(source).resolve()))

from nomos.auth.authenticator import AgentAuthenticator  # noqa: E402
from nomos.auth.writ_factory import WritFactory  # noqa: E402
from nomos.config.settings import load_config  # noqa: E402
from nomos.level_0.crypto.signing import KeyPair  # noqa: E402
from nomos.level_0.types import CouncilMember, Intent  # noqa: E402
from nomos.level_0.types.runtime_context import ToolRuntimeContext  # noqa: E402
from nomos.level_0.types.tool_call import ToolCallRequest  # noqa: E402
from nomos.level_0.types.writ import ToolCallWrit  # noqa: E402
from nomos.llm.council_agent import IntentEvaluation  # noqa: E402
from nomos.service.council_service import CouncilService  # noqa: E402
from nomos.service.schemas import AuthorizeInput  # noqa: E402
from nomos.store.base import AccountAuthSnapshot  # noqa: E402

from nemo_relay_nomos.runtime_context import runtime_context  # noqa: E402
from nemo_relay_nomos.settings import Settings  # noqa: E402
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


async def test_documented_runtime_setup_uses_the_authenticated_account_grant(tmp_path):
    guide = (Path(__file__).resolve().parents[1] / "docs/runtime-context.md").read_text(encoding="utf-8")

    def example(section, language):
        return guide.split(section, 1)[1].split(f"```{language}\n", 1)[1].split("```", 1)[0]

    worker_toml = example("### Worker configuration", "toml")
    config = tomllib.loads("[[plugins.dynamic]]\n" + worker_toml)["plugins"]["dynamic"][0]["config"]
    account = "example-agent"
    council_id = "example-council"
    token = secrets.token_urlsafe()
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    envelope = json.loads(example("## Host-to-worker payload", "json"))
    call = envelope["data"]["runtime_context"]
    tool = call["tool_name"]
    worker = Settings.from_config(
        base_config(
            **config,
            connection={"agent_id": account, "council_id": council_id, "auth_token": token},
            guard={"include": [tool]},
            tools={tool: {"executor": "local"}},
        )
    )
    ctx = SimpleNamespace(tool_name=tool, tool_call_id=call["tool_call_id"], execution_context=envelope)
    forwarded = runtime_context(ctx, call["arguments"], worker)
    assert forwarded == json.loads(example("## Worker-to-Council payload", "json"))

    # Load the actual documentation snippet with the production Council loader.
    council_yaml = tmp_path / "council.yaml"
    council_yaml.write_text(example("### Council account permission", "yaml"), encoding="utf-8")
    settings = load_config(str(council_yaml))
    assert settings.require_auth is True
    settings.council_id = council_id
    settings.council_key_path = str(tmp_path / "keys")
    settings.opa.enabled = False  # No external policy/model calls in this test.
    service = CouncilService(settings)
    directory = Mock(
        get_auth_snapshot=AsyncMock(),
        get_rate_limit_count=AsyncMock(return_value=0),
        verify_account_integrity=Mock(return_value=True),
    )
    service._authenticator = AgentAuthenticator(directory)
    evaluate = AsyncMock(return_value=IntentEvaluation(decision="approve", reasoning="Fixture review"))
    service._agents.append(
        SimpleNamespace(
            member_id="member", display_name="Member", provider_name="fixture", evaluate_intent=evaluate
        )
    )
    service.council.register_council_member(
        CouncilMember(member_id="member", display_name="Member", public_key_hex="", weight=1)
    )
    request = AuthorizeInput(
        api_version="v2",
        agent_id=worker.connection.agent_id,
        auth_token=worker.connection.auth_token,
        council_id=worker.connection.council_id,
        description="Create one requested directory",
        target_resource="/workspace/project/reports",
        justification="Requested by the user for this test",
        tool_call=StructuredToolCall.build(tool, call["arguments"], worker.tool_call.subject).authorization(
            forwarded
        ),
    )

    def account_with(*scopes):
        return AccountAuthSnapshot(
            account,
            {"token_hash": token_hash, "enabled": "1"},
            frozenset(scopes),
            frozenset({council_id}),
        )

    try:
        directory.get_auth_snapshot.return_value = account_with("tool:write")
        denied = await service.authorize(request)
        assert (denied.status, denied.error_code) == ("error", "untrusted_runtime_context")
        evaluate.assert_not_awaited()

        directory.get_auth_snapshot.return_value = account_with("tool:write", "runtime_context:attest")
        approved = await service.authorize(request)
        assert approved.status == "approved", approved.error
        evaluate.assert_awaited_once()
        reviewed = evaluate.await_args.args[0]
        assert reviewed.agent_id == account
        assert reviewed._trusted_runtime_context.model_dump(mode="json") == forwarded
        directory.get_auth_snapshot.assert_awaited_with(token_hash)
    finally:
        await service.aclose()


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
