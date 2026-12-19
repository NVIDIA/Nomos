# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared service doubles and real-OPA evaluation for policy contract tests."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from nomos.config.settings import CouncilSettings, OPAConfig
from nomos.level_0.types import Attestation, AttestationVector, Intent, ToolCallRequest
from nomos.opa import OPAPolicyDecision, build_intent_filter_input
from nomos.service.council_service import CouncilService


class RecordingOPAClient:
    """Capture policy inputs and return a fixed decision or evaluation error."""

    def __init__(self, decision: OPAPolicyDecision | None = None, error: Exception | None = None):
        self.decision = decision or OPAPolicyDecision(allow=True)
        self.error = error
        self.calls = []

    async def evaluate(self, input_doc):
        self.calls.append(input_doc)
        if self.error is not None:
            raise self.error
        return self.decision

    async def aclose(self) -> None:
        """Match the service's shutdown interface without opening a connection."""


def make_opa_service(tmp_path, *, fail_closed: bool = True) -> CouncilService:
    """Build an isolated no-model service for authorization boundary tests."""
    settings = CouncilSettings(
        council_id="opa-test-council",
        require_auth=False,
        require_justification=True,
        llm_backends={},
        members=[],
        council_key_path=str(tmp_path),
        opa=OPAConfig(enabled=True, fail_closed=fail_closed),
    )
    return CouncilService(settings)


def make_fast_path_attestation(*, read_only: bool) -> AttestationVector:
    """Return a complete response for a synthetic catalog with one question."""
    return AttestationVector(
        model_version="decision-model-fixture",
        catalog_version="fast-path-fixture",
        attestations=[
            Attestation(
                question_id="read_only_operation",
                category="risk",
                qtype="noul",
                value=0.99 if read_only else 0.01,
                confidence=0.98,
                tier="triage",
                polarity="safe",
            )
        ],
    )


def evaluate_shell_policy(
    command, denied_commands=(), *, analysis_override=None, profile="local-bash"
):
    """Evaluate projected structured arguments with the configured real OPA binary."""
    binary = os.environ.get("NOMOS_TEST_OPA_BINARY")
    if not binary:
        pytest.skip("Set NOMOS_TEST_OPA_BINARY to run the actual Rego engine")
    material = ToolCallRequest(
        tool_name="shell.run", arguments={"command": command}, subject="user-1"
    )
    intent = Intent.create(
        agent_id="agent-1",
        description="Run a local command",
        target_resource="shell.run",
        command_type="api",
        operation=material.to_operation(),
    )
    intent._tool_review_material = material
    config = OPAConfig(
        url="https://opa.example",
        forward_tool_arguments=True,
        policy_id=profile,
        shell_command_arguments={"shell.run": "command"},
        denied_shell_commands=list(denied_commands),
    )
    document = build_intent_filter_input(
        intent, request_type="authorize", authenticated=True, opa_config=config
    )
    if analysis_override is not None:
        document["intent"]["shell_analysis"] = analysis_override
    return evaluate_policy_input(document)


def evaluate_policy_input(document, *, sensitive_path=None):
    """Evaluate an actual OPA-client input against the bundled Rego policy."""
    binary = os.environ.get("NOMOS_TEST_OPA_BINARY")
    if not binary:
        pytest.skip("Set NOMOS_TEST_OPA_BINARY to run the actual Rego engine")
    policy = Path(__file__).resolve().parents[1] / "policies" / "intent_filter.rego"
    query = "data.nomos.intent.decision"
    if sensitive_path is not None:
        document = {**document, "protected": sensitive_path}
        query += " with data.nomos.intent.sensitive_paths as {input.protected}"
    completed = subprocess.run(
        [
            binary,
            "eval",
            "--format=json",
            "--data",
            str(policy),
            "--stdin-input",
            query,
        ],
        input=json.dumps(document),
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    return json.loads(completed.stdout)["result"][0]["expressions"][0]["value"]
