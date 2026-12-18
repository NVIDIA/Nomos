# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Request-local usage through the Council, MCP handlers and gRPC proxy."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from google.protobuf.json_format import MessageToDict
from mcp import types
from mcp.server.lowlevel import Server

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.permissions import ALL_PERMISSIONS
from nomos.config.settings import CouncilCatalogSettings, CouncilSettings
from nomos.grpc.mcp_client import parse_mcp_tool_result
from nomos.grpc.server import CouncilGrpcProxy
from nomos.grpc.v1 import council_pb2
from nomos.llm import council_agent
from nomos.llm.base import LLMResponse
from nomos.mcp_server import tools
from nomos.opa import OPAPolicyDecision
from nomos.service.council_service import CouncilService
from nomos.service.registry import CouncilRegistry
from nomos.service.schemas import AuthorizeInput, ProposeIntentInput

_REQUEST = {
    "agent_id": "reader",
    "correlation_id": "shared-client-label",
    "description": "Inspect the workspace status file",
    "target_resource": "/workspace/status",
    "justification": "Check workspace status",
    "command": "/bin/cat /workspace/status",
    "working_directory": "/workspace",
}
_APPROVE = '{"decision":"approve","reasoning":"Read-only status check."}'
_ZERO = {
    "backend_attempts": 0,
    "retries": 0,
    "fallback_attempts": 0,
    "known_input_tokens": 0,
    "known_output_tokens": 0,
    "missing_usage_attempts": 0,
    "unresolved_admissions": 0,
    "sdk_retries_possible": False,
    "complete": True,
    "total_tokens": 0,
}


@pytest_asyncio.fixture
async def council(monkeypatch, tmp_path, request):
    complete = AsyncMock()

    class Backend:
        def __init__(self, **kwargs):
            self.complete = complete

        def provider_name(self):
            return "openai"

    monkeypatch.setattr(council_agent, "_backend_class", lambda provider: Backend)
    monkeypatch.setattr(CouncilService, "init_redis", AsyncMock())
    settings = CouncilSettings.model_validate(
        {
            "council_id": "usage",
            "council_key_path": str(tmp_path / "keys"),
            "require_auth": False,
            "opa": {"enabled": False},
            "llm_max_retries": 0,
            "llm_backends": {"stub": {"provider": "openai", "model": "offline"}},
            "members": [{"id": name, "backend": "stub"} for name in ("alice", "bob")],
            **getattr(request, "param", {}),
        }
    )
    catalog = CouncilCatalogSettings(default_council_id="usage", councils={"usage": settings})
    observed = []
    registry = CouncilRegistry(catalog, on_authorize_output=observed.append)
    monkeypatch.setattr(tools, "get_registry", AsyncMock(return_value=registry))
    try:
        yield await registry.get(), complete, observed
    finally:
        await registry.aclose()


@pytest.mark.asyncio
async def test_concurrent_proposal_and_authorization_isolate_parallel_member_usage(council):
    service, complete, observed = council
    barrier = asyncio.Barrier(4)

    async def respond(messages, **kwargs):
        await asyncio.wait_for(barrier.wait(), timeout=3)
        if "proposal-only" in messages[-1].content:
            return LLMResponse(content="malformed", usage={"input_tokens": 7})
        return LLMResponse(content=_APPROVE, usage={"prompt_tokens": 5, "completion_tokens": 0})

    complete.side_effect = respond
    auth, proposal = await asyncio.gather(
        service.authorize(AuthorizeInput(**_REQUEST)),
        service.propose_intent(
            ProposeIntentInput(**{**_REQUEST, "description": "Inspect proposal-only status"})
        ),
    )
    assert complete.await_count == 4
    assert auth.request_id and proposal.request_id and auth.request_id != proposal.request_id
    assert auth.correlation_id == proposal.correlation_id == _REQUEST["correlation_id"]
    assert auth.loaded_runtime_identity is None and proposal.loaded_runtime_identity is None
    assert auth.status == "approved"
    assert auth.model_dump()["model_usage"] == {
        **_ZERO,
        "backend_attempts": 2,
        "known_input_tokens": 10,
        "total_tokens": 10,
    }
    assert observed == [auth]
    assert proposal.error_code == "review_failed"
    assert proposal.model_dump()["model_usage"] == {
        **_ZERO,
        "backend_attempts": 2,
        "known_input_tokens": 14,
        "missing_usage_attempts": 2,
        "complete": False,
        "total_tokens": None,
    }

    early = await service.authorize(AuthorizeInput(**_REQUEST, api_version="unsupported"))
    assert early.status == "error"
    assert early.model_dump()["model_usage"] == _ZERO
    assert complete.await_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("rpc", ["Authorize", "ProposeIntent"])
async def test_mcp_and_grpc_preserve_partial_usage_and_omit_unavailable_usage(council, rpc):
    _, complete, _ = council
    # Counts beyond protobuf Struct's integer precision must not round silently.
    complete.return_value = LLMResponse(
        content=_APPROVE, usage={"input_tokens": 2**53 + 1, "output_tokens": 3}
    )
    server = Server("test")
    tools.register_server_handlers(server, config_file="unused")

    async def dispatch(name, arguments):
        params = types.CallToolRequestParams(name=name, arguments=arguments)
        handler = server.request_handlers[types.CallToolRequest]
        result = await handler(types.CallToolRequest(params=params))
        assert not result.root.isError
        assert result.root.structuredContent["result"] == result.root.content[0].text
        return parse_mcp_tool_result(result.root)

    proxy = CouncilGrpcProxy(Mock(call_tool=dispatch), "http://offline.invalid")
    context = Mock(invocation_metadata=lambda: ())
    response = await getattr(proxy, rpc)(
        council_pb2.CouncilToolRequest(raw_json=json.dumps(_REQUEST)), context
    )
    expected = {
        **_ZERO,
        "backend_attempts": 2,
        "known_output_tokens": 6,
        "missing_usage_attempts": 2,
        "complete": False,
        "total_tokens": None,
    }
    structured = MessageToDict(response.result)
    raw = json.loads(response.raw_json)
    assert structured["model_usage"] == raw["model_usage"] == expected
    assert structured["request_id"] == raw["request_id"]
    assert structured["correlation_id"] == raw["correlation_id"] == _REQUEST["correlation_id"]
    assert "loaded_runtime_identity" not in raw

    # Registry rejects missing v2 selection before a service request exists.
    refused = await dispatch(response.tool_name.replace("council_", "council_v2_"), _REQUEST)
    assert refused.data["error"]
    assert "model_usage" not in refused.data
    assert complete.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("allow", "expected"), [(True, "policy_allowed"), (False, "denied")])
async def test_authenticated_policy_inspection_reports_zero_model_calls(
    council, monkeypatch, allow, expected
):
    service, complete, _ = council
    identity = AgentIdentity(
        agent_id="reader",
        display_name="Reader",
        permissions=set(ALL_PERMISSIONS),
        councils={service.council_id},
    )
    monkeypatch.setattr(service, "_authenticate", AsyncMock(return_value=identity))
    monkeypatch.setattr(
        service, "_evaluate_opa_filter", AsyncMock(return_value=OPAPolicyDecision(allow=allow))
    )
    result = await service.authorize(AuthorizeInput(**_REQUEST, policy_only=True))
    assert result.status == expected
    assert result.loaded_runtime_identity == service.loaded_runtime_identity
    assert result.writ is None
    assert result.model_dump()["model_usage"] == _ZERO
    complete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "council",
    [
        {
            "chairman": {
                "enabled": True,
                "backend": "stub",
                "allow_quorum": True,
                "system_prompt_override": "Choose a threshold.",
            },
            "members": [
                {"id": "alice", "backend": "stub"},
                {"id": "bob", "backend": "stub"},
                {"id": "carol", "backend": "stub", "system_prompt_override": "Unavailable seat."},
            ],
        }
    ],
    indirect=True,
)
async def test_quorum_approval_includes_chairman_and_failed_member_usage(council):
    service, complete, _ = council

    async def respond(messages, **kwargs):
        if "Unavailable seat." in messages[0].content:
            raise TimeoutError
        content = _APPROVE
        if "Choose a threshold." in messages[0].content:
            content = '{"threshold":"quorum","reasoning":"Low-risk read."}'
        return LLMResponse(content=content, usage={"input_tokens": 3, "output_tokens": 1})

    complete.side_effect = respond
    result = await service.authorize(AuthorizeInput(**_REQUEST))
    assert result.status == "approved"
    assert result.chairman.threshold == "quorum"
    assert complete.await_count == 4
    assert result.model_dump()["model_usage"] == {
        **_ZERO,
        "backend_attempts": 4,
        "known_input_tokens": 9,
        "known_output_tokens": 3,
        "missing_usage_attempts": 1,
        "complete": False,
        "total_tokens": None,
    }
