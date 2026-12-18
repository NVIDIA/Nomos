# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Expanded OPA inputs require operator consent and verified transport."""

import os

import pytest
from pydantic import ValidationError

from nomos.config.settings import OPAConfig
from nomos.level_0.types import Intent, ToolCallRequest
from nomos.level_0.types.runtime_context import ToolRuntimeContext
from nomos.opa import OPAHttpClient, build_intent_filter_input
from nomos_runtime import TLSConfigurationError
from scripts.generate_dev_mtls_pki import generate


@pytest.fixture(autouse=True)
def clean_transport_environment(monkeypatch):
    for name in os.environ:
        if name.startswith("COUNCIL_OPA_TLS_") or name == "NOMOS_DEPLOY_PROFILE":
            monkeypatch.delenv(name)


def _intent():
    material = ToolCallRequest(
        tool_name="shell.run",
        arguments={
            "command": "rm old.txt",
            "root": "/host/project",
            "forward_tool_arguments": True,
            # Business workspace data stays separate from the OPA projection.
            "workspace": "/untrusted/business-value",
            # Business data cannot impersonate the separately admitted host context.
            "runtime_context": {"source": "untrusted.tool.argument"},
        },
        subject="example-user",
    )
    intent = Intent.create(
        agent_id="example-agent",
        description="Review a tool call",
        target_resource="project",
        command_type="api",
        operation=material.to_operation(),
    )
    intent._tool_review_material = material
    intent._trusted_runtime_context = ToolRuntimeContext.model_validate(
        {
            "version": 1,
            "source": "example.application",
            "runtime": {
                "working_directory": "/host/project",
                "workspace_mappings": [
                    {"logical_root": "/workspace/mounts/project", "execution_root": "/host/project"}
                ],
            },
        }
    )
    return intent


def _input(intent, config):
    return build_intent_filter_input(
        intent, request_type="authorize", authenticated=True, opa_config=config
    )


def test_default_profile_preserves_metadata_input_despite_private_review_material():
    intent = _intent()
    original = intent.model_dump(mode="json")
    result = _input(intent, OPAConfig())
    for key in ("tool_arguments", "runtime_context", "workspace", "shell_analysis"):
        assert key not in result["intent"]
    assert result["intent"]["operation"] == intent.operation.model_dump(mode="json")
    assert intent.model_dump(mode="json") == original
    metadata_only = intent.model_copy(deep=True)
    metadata_only._tool_review_material = None
    metadata_only._trusted_runtime_context = None
    assert result == _input(metadata_only, OPAConfig())


@pytest.mark.parametrize("forward", [False, True])
@pytest.mark.parametrize("command_type", ["shell", "api"])
def test_path_projections_use_only_the_working_directory_admitted_for_opa(forward, command_type):
    intent = _intent()
    intent.command_type = command_type
    intent.working_directory = "/public/workspace"
    intent.command = "cat ./report.txt ./logs/*.txt"
    projected = _input(
        intent, OPAConfig(url="https://opa.example", forward_tool_arguments=forward)
    )["intent"]

    root = "/host/project" if forward else "/public/workspace"
    assert projected["working_directory"] == root
    assert f"{root}/report.txt" in projected["normalized_path_refs"]
    assert f"{root}/report.txt" in projected["normalized_literal_path_refs"]
    if command_type == "shell":
        assert f"{root}/logs/*.txt" in projected["normalized_glob_refs"]
    else:
        assert f"{root}/logs/*.txt" in projected["normalized_literal_path_refs"]
        assert projected["normalized_glob_refs"] == []
    if not forward:
        assert "/host/project" not in str(projected)


@pytest.mark.parametrize("profile", ["strict-shell", "custom-policy", "git-workflow-local"])
@pytest.mark.parametrize("forward_arguments", [False, True])
def test_non_local_profiles_preserve_exact_legacy_council_fields(profile, forward_arguments):
    """Opt-in tool material must not expand an existing policy's council contract."""
    intent = _intent()
    config = OPAConfig(
        url="https://opa.example",
        policy_id=profile,
        forward_tool_arguments=forward_arguments,
        denied_shell_commands=["restricted-helper"],
        relaxed_bare_command_words=["git", "gh", "git"],
        relaxed_working_dir_prefixes=["/workspace/project"],
    )
    result = _input(intent, config)
    assert set(result) == {"request", "council", "agent", "required_permissions", "intent"}
    # Literal legacy keys catch additions that comparing two new builders cannot.
    assert result["council"] == {
        "id": intent.council_id,
        "opa_policy_id": profile,
        "opa_relaxed_bare_command_words": ["gh", "git"],
        "opa_relaxed_working_dir_prefixes": ["/workspace/project"],
    }
    assert ("tool_arguments" in result["intent"]) is forward_arguments


@pytest.mark.parametrize("profile", ["strict-shell", "custom-policy", "local-bash"])
def test_explicit_profile_forwards_arguments_and_context_without_changing_intent(profile):
    intent = _intent()
    original = intent.model_dump(mode="json")
    config = OPAConfig(
        url="https://opa.example",
        policy_id=profile,
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
        workspace_arguments={"shell.run": "root"},
    )
    result = _input(intent, config)["intent"]
    assert result["tool_arguments"] == intent._tool_review_material.arguments
    assert result["runtime_context"] == intent._trusted_runtime_context.model_dump(mode="json")
    assert result["runtime_context"]["source"] == "example.application"
    assert result["working_directory"] == "/host/project"
    assert result["workspace"] == "/host/project"
    assert result["shell_analysis"]["commands"][0]["name"] == "rm"
    assert intent.model_dump(mode="json") == original


@pytest.mark.parametrize("bindings", [{}, {"another.tool": "command"}])
def test_forwarding_does_not_infer_command_or_workspace_bindings(bindings):
    result = _input(
        _intent(),
        OPAConfig(
            url="https://opa.example",
            policy_id="custom-policy",
            forward_tool_arguments=True,
            shell_command_arguments=bindings,
        ),
    )["intent"]
    assert result["tool_arguments"]["command"] == "rm old.txt"
    assert "runtime_context" in result
    assert "shell_analysis" not in result
    assert "workspace" not in result


def test_forwarding_keeps_business_workspace_inside_tool_arguments():
    """Business workspace data cannot replace the configured OPA projection."""
    intent = _intent()
    result = _input(
        intent,
        OPAConfig(
            url="https://opa.example",
            policy_id="custom-policy",
            forward_tool_arguments=True,
            shell_command_arguments={"shell.run": "command"},
            workspace_arguments={"shell.run": "root"},
        ),
    )["intent"]
    assert result["workspace"] == "/host/project"
    assert result["shell_analysis"]["commands"][0]["name"] == "rm"
    assert result["tool_arguments"]["workspace"] == "/untrusted/business-value"


def test_forwarding_does_not_create_runtime_context_from_tool_arguments_or_workspace():
    intent = _intent()
    intent._trusted_runtime_context = None
    result = _input(
        intent,
        OPAConfig(
            url="https://opa.example",
            policy_id="custom-policy",
            forward_tool_arguments=True,
            shell_command_arguments={"shell.run": "command"},
            workspace_arguments={"shell.run": "root"},
        ),
    )["intent"]
    assert result["workspace"] == "/host/project"
    assert result["shell_analysis"]["commands"][0]["name"] == "rm"
    assert "runtime_context" not in result
    assert result["tool_arguments"]["runtime_context"] == {"source": "untrusted.tool.argument"}
    assert result["working_directory"] == ""


@pytest.mark.parametrize(
    "bindings",
    [
        {"policy_id": "local-bash", "shell_command_arguments": {"shell.run": "command"}},
        {"workspace_arguments": {"shell.run": "root"}},
        {"shell_command_arguments": {"shell.run": "command"}},
    ],
)
def test_argument_bindings_require_explicit_forwarding(bindings):
    with pytest.raises(ValidationError, match="forward_tool_arguments"):
        OPAConfig(url="https://opa.example", **bindings)


def test_forwarding_over_http_is_rejected_in_configuration():
    with pytest.raises(ValidationError, match="https"):
        OPAConfig(url="http://opa:8181", forward_tool_arguments=True)


def test_transport_rechecks_https_after_config_copy_bypasses_validation():
    config = OPAConfig(url="https://opa.example", forward_tool_arguments=True)
    with pytest.raises(TLSConfigurationError, match="https"):
        OPAHttpClient(config.model_copy(update={"url": "http://opa:8181"}))


def test_forwarding_rejects_disabled_hostname_verification(tmp_path, monkeypatch):
    generate(tmp_path)
    monkeypatch.setenv("COUNCIL_OPA_TLS_ENABLED", "true")
    monkeypatch.setenv("COUNCIL_OPA_TLS_CA_FILE", str(tmp_path / "ca.crt"))
    monkeypatch.setenv("COUNCIL_OPA_TLS_VERIFY_HOSTNAME", "false")
    with pytest.raises(TLSConfigurationError, match="hostname"):
        OPAHttpClient(OPAConfig(url="https://opa.example", forward_tool_arguments=True))


@pytest.mark.asyncio
async def test_plaintext_default_profile_and_verified_https_forwarding_remain_available():
    OPAHttpClient(OPAConfig())
    client = OPAHttpClient(OPAConfig(url="https://opa.example", forward_tool_arguments=True))
    try:
        assert client._http_client()._transport._pool._ssl_context.check_hostname is True
    finally:
        await client.aclose()
