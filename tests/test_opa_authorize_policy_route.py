# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Structured authorization through the actual OPA projection and bundled policy.

Only authentication and model answers are frozen. OPA evaluates the input the
service supplies, and the service runs its real routing, audit and Writ paths.
No shell command or external model is executed by these tests.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.permissions import ALL_PERMISSIONS
from nomos.config.settings import (
    CouncilSettings,
    OPAConfig,
    SystemOneConfig,
    SystemOneFastPathConfig,
    SystemOneMutationFastPathConfig,
)
from nomos.level_0.types import (
    Attestation,
    AttestationVector,
    CouncilMember,
    Intent,
    ToolCallRequest,
)
from nomos.level_1.ledger import LedgerEntryType
from nomos.llm.council_agent import IntentEvaluation
from nomos.opa import parse_opa_decision
from nomos.service import council_service
from nomos.service.council_service import CouncilService
from nomos.service.schemas import AuthorizeInput
from tests.opa_test_support import evaluate_policy_input


class EvaluatingOPAClient:
    """Record and evaluate the service's input without constructing another Intent."""

    def __init__(self):
        self.calls = []

    async def evaluate(self, input_doc):
        self.calls.append(input_doc)
        result = evaluate_policy_input(input_doc)
        # OPA response metadata cannot certify the service's shell analysis.
        result["metadata"]["fully_parsed"] = True
        return parse_opa_decision({"result": result})


def _service(tmp_path, monkeypatch, mode):
    """Make model scores otherwise eligible and let real Council review deny."""
    mutation = mode != "read_only"
    service = CouncilService(
        CouncilSettings(
            council_id="test",
            require_auth=False,
            members=[],
            council_key_path=str(tmp_path / "keys"),
            opa=OPAConfig(
                enabled=True,
                url="https://opa.example",
                policy_id="local-bash",
                forward_tool_arguments=True,
                shell_command_arguments={"shell.run": "command"},
                denied_shell_commands=["restricted-helper"],
            ),
            system_one=SystemOneConfig(
                enabled=True,
                provider="external",
                base_url="https://model.example",
                model_version="synthetic-model",
                api_key="test-only-key",  # pragma: allowlist secret
                fast_path=SystemOneFastPathConfig(enabled=True),
                mutation_fast_path=SystemOneMutationFastPathConfig(
                    enabled=mutation,
                    question_limits={"prompt_injection": 0.20},
                    escalate_to_council=mode != "mutation_no_escalation",
                ),
            ),
        )
    )
    vector = AttestationVector(
        model_version="synthetic-model",
        catalog_version="synthetic-catalog",
        attestations=[
            Attestation(
                question_id="read_only_operation",
                category="risk",
                qtype="noul",
                value=0.01 if mutation else 0.99,
                confidence=0.98,
                tier="triage",
                polarity="safe",
            ),
            Attestation(
                question_id="risk_level",
                category="risk",
                qtype="choice",
                value="low",
                confidence=0.99,
                tier="risk",
                detail={"confidence_source": "reported"},
            ),
            *[
                Attestation(
                    question_id=question_id,
                    category="risk",
                    qtype="noul",
                    value=0.01,
                    confidence=0.98,
                    tier="triage",
                    polarity="adverse",
                )
                for question_id in (
                    "read_danger",
                    "broad_or_enumerating_read",
                    "discloses_sensitive_content",
                    "prompt_injection",
                )
            ],
        ],
    )
    service._system_one_client = SimpleNamespace(evaluate=AsyncMock(return_value=vector))
    service._opa_client = EvaluatingOPAClient()
    identity = AgentIdentity(
        agent_id="app-service",
        display_name="Test application",
        permissions=set(ALL_PERMISSIONS),
        councils={"test"},
    )
    monkeypatch.setattr(
        service,
        "_resolve_pre_intent_agent",
        AsyncMock(return_value=(identity, None)),
    )
    reviewed = []

    async def evaluate(intent):
        reviewed.append(intent)
        return IntentEvaluation(decision="deny", reasoning="Council reviewed this proposal")

    service._agents.append(
        SimpleNamespace(
            member_id="member",
            display_name="Member",
            provider_name="synthetic",
            evaluate_intent=evaluate,
        )
    )
    service.council.register_council_member(
        CouncilMember(member_id="member", display_name="Member", public_key_hex="", weight=1),
    )
    return service, reviewed


def _request(arguments, *, tool_name="shell.run"):
    return AuthorizeInput(
        api_version="v2",
        agent_id="app-service",
        council_id="test",
        description="Review the actual structured operation",
        justification="Exercise the authorization and policy route",
        blast_radius="The exact operation in the structured arguments",
        tool_call=ToolCallRequest(tool_name=tool_name, subject="user-1", arguments=arguments),
    )


def _review(service):
    ledger = service.council.ledger
    records = [
        entry.payload
        for index in range(ledger.length())
        if (entry := ledger.get(index)).entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
    ]
    assert len(records) == 1
    return records[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["read_only", "mutation", "mutation_no_escalation"])
@pytest.mark.parametrize(
    "arguments",
    [
        {"command": "echo ready; restricted-helper task"},
        {"command": "echo ready | restricted-helper task"},
        {"command": "echo ready |& restricted-helper task"},
        {"command": "echo ready & restricted-helper task"},
        {"command": 'restricted-helper "$REPORT_PATH"'},
    ],
)
async def test_structured_authorization_supplies_actual_material_to_opa_veto(
    tmp_path,
    monkeypatch,
    mode,
    arguments,
):
    service, reviewed = _service(tmp_path, monkeypatch, mode)
    result = await service.authorize(_request(arguments))
    assert result.status == "denied"
    assert result.writ is None
    assert result.policy.source == "opa"
    assert "configured shell policy" in result.error
    assert reviewed == []
    service._system_one_client.evaluate.assert_not_awaited()
    (actual,) = service._opa_client.calls
    assert actual["intent"]["tool_arguments"] == arguments
    assert actual["intent"]["operation"]["tool_name"] == "shell.run"
    assert any(
        c["name"] == "restricted-helper" for c in actual["intent"]["shell_analysis"]["commands"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["read_only", "mutation", "mutation_no_escalation"])
@pytest.mark.parametrize(
    "case",
    [
        "incomplete",
        "missing_command",
        "missing_analysis",
        "malformed_analysis",
        "complete",
        "unbound",
    ],
)
async def test_bound_analysis_completeness_controls_both_real_fast_paths(
    tmp_path,
    monkeypatch,
    mode,
    case,
):
    service, reviewed = _service(tmp_path, monkeypatch, mode)
    arguments = {"command": 'cat "$REPORT_PATH"' if case == "incomplete" else "echo hello"}
    if case == "missing_command":
        arguments = {"other": "echo hello"}
    if case == "incomplete":
        # Agent-controlled argument fields are not the service's analysis.
        arguments["fully_parsed"] = True
        arguments["shell_analysis"] = {"fully_parsed": True}
    if case in ("missing_analysis", "malformed_analysis"):
        original = council_service.build_intent_filter_input

        def missing(*args, **kwargs):
            document = original(*args, **kwargs)
            if case == "missing_analysis":
                document["intent"].pop("shell_analysis", None)
            else:
                document["intent"]["shell_analysis"]["fully_parsed"] = 1
            return document

        monkeypatch.setattr(council_service, "build_intent_filter_input", missing)
    tool_name = "catalog.lookup" if case == "unbound" else "shell.run"
    result = await service.authorize(_request(arguments, tool_name=tool_name))
    (actual,) = service._opa_client.calls
    assert actual["intent"]["tool_arguments"] == arguments
    assert result.opa_evaluation.state == "evaluated"
    assert result.opa_evaluation.decision == "allow"
    expected_fast = case in ("complete", "unbound")
    record = _review(service)
    fast = record["attestation"]["fast_path" if mode == "read_only" else "mutation_fast_path"]
    assert fast["approved"] is expected_fast
    assert len(reviewed) == (0 if expected_fast else 1)
    if expected_fast:
        assert result.status == "approved", result.error
        assert result.writ is not None
        assert fast["failed"] == []
    else:
        assert result.status == "denied"
        assert result.writ is None
        assert fast["council_required"] is True
        assert fast["failed"] == ["bound shell analysis is incomplete or unavailable"]
        assert "_opa_shell_analysis_complete" not in reviewed[0].model_dump()
        for path in ("fast_path", "mutation_fast_path"):
            assert record["attestation"][path]["approved"] is False
            assert record["attestation"][path]["council_required"] is True
    if case in ("incomplete", "missing_command"):
        assert actual["intent"]["shell_analysis"]["fully_parsed"] is False
    elif case == "complete":
        assert actual["intent"]["shell_analysis"]["fully_parsed"] is True
    elif case == "malformed_analysis":
        assert actual["intent"]["shell_analysis"]["fully_parsed"] == 1
    else:
        assert "shell_analysis" not in actual["intent"]


def test_agent_cannot_supply_private_completeness_state():
    intent = Intent.create(
        agent_id="app-service",
        description="Test private routing state",
        target_resource="example",
        command="echo hello",
    )
    payload = intent.model_dump()
    payload["_opa_shell_analysis_complete"] = True
    restored = Intent.model_validate(payload)
    assert restored._opa_shell_analysis_complete is None
    intent._opa_shell_analysis_complete = True
    assert intent.model_copy()._opa_shell_analysis_complete is True
    assert "_opa_shell_analysis_complete" not in intent.model_dump()
