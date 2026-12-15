# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Structured OPA inputs, explicit allow/deny outcomes and command prohibitions."""

import json
from pathlib import Path
from types import MappingProxyType

import pytest
from pydantic import ValidationError

from nomos.config.settings import OPAConfig
from nomos.level_0.types import Intent, ToolCallRequest
from nomos.level_1.ledger.entry import LedgerEntryType
from nomos.opa import (
    OPAEvaluationError,
    OPAHttpClient,
    OPAPolicyDecision,
    build_intent_filter_input,
    parse_opa_decision,
)
from nomos.opa.shell_analysis import analyze_shell_command
from nomos.service.schemas import AuthorizeInput
from tests.opa_test_support import (
    RecordingOPAClient,
    evaluate_policy_input,
    evaluate_shell_policy,
    make_opa_service,
)


@pytest.mark.parametrize(
    "command",
    [
        "echo hello",
        "echo hello; sudo id",
        "echo hello\nid",
        "/bin/rm -rf directory",
        "sudo id",
        "su -lp root",
        "chmod 777 file",
        "rm -- -rf",
        "git status",
        "python3 script.py",
        "python -c 'pass'",
        "/tmp/echo hi",
        "cat file | head",
        "echo hi &",
    ],
)
def test_literal_command_analysis(command):
    assert analyze_shell_command(command)["fully_parsed"] is True


@pytest.mark.parametrize(
    "command",
    [
        None,
        "",
        "echo 'unterminated",
        "echo $(id)",
        "echo `id`",
        "rm *",
        "X=1 echo hi",
        "echo hi > out",
        "bash -lc 'printf sample'",
        "echo hi\x00",
        "a" * 16385,
    ],
)
def test_opaque_or_unsupported_syntax_is_not_fully_parsed(command):
    assert analyze_shell_command(command)["fully_parsed"] is False


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n"])
@pytest.mark.parametrize("leading", ["", " \n\t"])
def test_newline_preserves_literal_argument_boundaries(separator, leading):
    analysis = analyze_shell_command(f"{leading}rm old.txt{separator}echo -rf")
    expected = [{"executable": "rm", "name": "rm", "argv": ["old.txt"]}]
    if separator == "\n":
        expected.append({"executable": "echo", "name": "echo", "argv": ["-rf"]})
    assert analysis["fully_parsed"] is (separator == "\n")
    assert analysis["commands"] == expected
    destructive = analyze_shell_command(f"{leading}rm -rf old.txt{separator}echo ok")
    assert destructive["commands"][0]["argv"] == ["-rf", "old.txt"]


def test_quoted_newline_is_not_skipped_as_leading_source_whitespace():
    assert analyze_shell_command("'\n' rm -rf output")["commands"] == []


def test_helm_policy_matches_source():
    root = Path(__file__).resolve().parents[1]
    assert (root / "policies/intent_filter.rego").read_bytes() == (
        root / "deploy/kubernetes/nomos/files/policies/intent_filter.rego"
    ).read_bytes()


def test_profile_binding_is_explicit_and_empty_profile_is_rejected():
    assert OPAConfig().shell_command_arguments == {}
    with pytest.raises(ValidationError):
        OPAConfig(policy_id="local-bash")
    with pytest.raises(ValidationError):
        OPAConfig(
            url="https://opa.example",
            forward_tool_arguments=True,
            shell_command_arguments={"bash": ""},
        )


@pytest.mark.parametrize("policy_id", ["strict-shell", "custom-policy", "local-bash"])
@pytest.mark.parametrize("include_new_name", [False, True])
@pytest.mark.parametrize("old_binding", [{}, {"shell.run": "command"}])
@pytest.mark.parametrize("mapping_type", [dict, MappingProxyType])
def test_obsolete_shell_binding_name_is_rejected(
    policy_id, include_new_name, old_binding, mapping_type
):
    config = {
        "url": "https://opa.example",
        "forward_tool_arguments": True,
        "policy_id": policy_id,
        "shell_tool_arguments": old_binding,
    }
    if include_new_name:
        config["shell_command_arguments"] = {"shell.run": "command"}
    with pytest.raises(ValidationError, match=r"renamed to opa\.shell_command_arguments"):
        OPAConfig.model_validate(mapping_type(config))


def test_actual_arguments_are_live_opa_input_and_do_not_change_durable_binding():
    material = ToolCallRequest(
        tool_name="shell.run",
        arguments={"command": "rm -rf dir", "nested": {"x": 1}},
        subject="user-1",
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
        policy_id="local-bash",
        shell_command_arguments={"shell.run": "command"},
    )
    result = build_intent_filter_input(
        intent, request_type="authorize", authenticated=True, opa_config=config
    )
    assert result["intent"]["tool_arguments"] == material.arguments
    assert result["intent"]["shell_analysis"]["commands"] == [
        {"executable": "rm", "name": "rm", "argv": ["-rf", "dir"]}
    ]
    result["intent"]["tool_arguments"]["nested"]["x"] = 2
    assert material.arguments["nested"]["x"] == 1
    assert "arguments" not in intent.model_dump(mode="json")["operation"]
    assert "tool_arguments" not in intent.model_dump(mode="json")
    ordinary = build_intent_filter_input(intent, request_type="authorize", authenticated=True)
    assert "tool_arguments" not in ordinary["intent"]
    assert "shell_analysis" not in ordinary["intent"]


@pytest.mark.parametrize(
    ("allow", "decision"),
    [(True, "deny"), (False, "allow"), (False, "unknown")],
)
def test_contradictory_decisions_fail_closed(allow, decision):
    with pytest.raises(OPAEvaluationError):
        parse_opa_decision(
            {"result": {"nomos_result_version": 1, "allow": allow, "decision": decision}}
        )


@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_explicit_opa_decision_needs_no_redundant_boolean(decision):
    parsed = parse_opa_decision({"result": {"nomos_result_version": 1, "decision": decision}})
    assert parsed.decision == decision
    assert parsed.allow is (decision == "allow")


@pytest.mark.parametrize("decision", ["allow", "forbidden"])
def test_obsolete_opa_discriminator_is_rejected(decision):
    with pytest.raises(OPAEvaluationError, match="obsolete"):
        parse_opa_decision(
            {"result": {"nomos_result_version": 1, "allow": False, "policy_decision": decision}}
        )


@pytest.mark.parametrize("decision", ["forbidden", 1, [], {}])
def test_invalid_explicit_opa_decision_is_rejected(decision):
    with pytest.raises(OPAEvaluationError):
        parse_opa_decision(
            {"result": {"nomos_result_version": 1, "allow": False, "decision": decision}}
        )


@pytest.mark.parametrize(
    "result",
    [
        {"decision": "allow", "allow": True, "allowed": False},
        {"decision": "deny", "allow": False, "allowed": True},
        {"decision": "allow", "allow": True, "allowed": 1},
        {"decision": "deny", "allow": None, "allowed": False},
    ],
)
def test_invalid_or_contradictory_versioned_boolean_aliases_are_rejected(result):
    with pytest.raises(OPAEvaluationError):
        parse_opa_decision({"result": {"nomos_result_version": 1, **result}})


@pytest.mark.parametrize("allow", [True, False])
def test_consistent_versioned_boolean_aliases_are_accepted(allow):
    assert (
        parse_opa_decision(
            {
                "result": {
                    "nomos_result_version": 1,
                    "decision": "allow" if allow else "deny",
                    "allow": allow,
                    "allowed": allow,
                }
            }
        ).allow
        is allow
    )


def _request(**kwargs):
    return AuthorizeInput(
        agent_id="agent-1", command="/bin/echo hello", working_directory="/tmp", **kwargs
    )


@pytest.mark.asyncio
async def test_policy_denial_blocks_models_and_attributes_the_reason(tmp_path, monkeypatch):
    service = make_opa_service(tmp_path)
    service._opa_client = RecordingOPAClient(
        OPAPolicyDecision(allow=False, decision="deny", reasons=["Policy reason"])
    )

    async def unexpected(*args, **kwargs):
        pytest.fail("A policy denial must not run model review")

    monkeypatch.setattr(service, "_run_code_review", unexpected)
    monkeypatch.setattr(service, "_run_pre_council_filter", unexpected)
    result = await service.authorize(_request())
    assert result.status == "denied"
    assert result.writ is None
    assert result.policy is not None
    assert result.policy.source == "opa"
    assert result.policy.policy_id == service._settings.opa.policy_id
    assert result.policy.reason == result.error
    assert result.policy.model_dump() == {
        "source": "opa",
        "policy_id": service._settings.opa.policy_id,
        "reason": result.error,
        "question_ids": [],
    }
    assert result.error.startswith("Denied by OPA policy:")
    assert service.council.get_workflow(result.decision_id) is None


def test_model_review_timings_still_update_overload_average(tmp_path, monkeypatch):
    service = make_opa_service(tmp_path)
    telemetry = []
    monkeypatch.setattr(service._telemetry, "publish_later", telemetry.append)
    for total_ms in (10_000, 20_000):
        service._publish_latency(
            tool="council_authorize",
            intent_id="intent-test",
            outcome="approved",
            stages={"total": total_ms},
            actors=[],
        )
    assert service._intent_latency_ewma_s == pytest.approx(12.0)
    assert len(telemetry) == 2


@pytest.mark.asyncio
async def test_normal_fail_closed_error_does_not_claim_a_policy_prohibition(tmp_path):
    service = make_opa_service(tmp_path)
    service._opa_client = RecordingOPAClient(error=OPAEvaluationError("unavailable"))
    result = await service.authorize(_request())
    assert result.status == "denied"  # Preserve the existing fail-closed API.
    assert "policy_decision" not in result.model_dump()


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("echo hello", "allow"),
        ("echo 'sudo rm -rf directory'", "allow"),
        ("/bin/mkdir demo", "allow"),
        ("git status", "allow"),
        ('cat "$TARGET"', "allow"),
        ("time git status", "allow"),
        ("/usr/bin/time git status", "allow"),
        ("nohup task", "allow"),
        ("python3 script.py", "allow"),
        ("npm test", "allow"),
        ("/workspace/project/build/test_runner --quick", "allow"),
        ("./build/test_runner --quick", "allow"),
        ("'/workspace/build tools/test runner' --quick", "allow"),
        ("/usr/local/bin/custom-tool hello", "allow"),
        ("/opt/tools/echo hello", "allow"),
        ("rm -rf directory", "deny"),
        ("/bin/rm -fr directory", "deny"),
        ("/workspace/build/rm -rf output", "deny"),
        ("./build/rm -rf output", "deny"),
        ("'./build tools/rm' -rf output", "deny"),
        ("rm -rf output " + "a " * 5000, "deny"),
        ("sudo " + "a" * 16400, "deny"),
        ("sudo id 'unterminated", "deny"),
        ("rm -r -f directory", "deny"),
        ("rm -rf *", "deny"),
        ("rm -rf /tmp/*", "deny"),
        ('rm -rf "$TARGET"', "deny"),
        ("echo 'rm -rf *'", "allow"),
        ("rm --recursive --force directory", "deny"),
        ("rm --rec --for output", "deny"),
        ("rm --r --f output", "deny"),
        ("rm -rf old.txt\necho ok", "deny"),
        ("rm -R --force directory", "deny"),
        ("sudo id", "deny"),
        ("/usr/bin/sudo id", "deny"),
        ("/custom/tools/sudo id", "deny"),
        ("su - root", "deny"),
        ("su -lc id", "deny"),
        ("/workspace/build/su -lc id", "deny"),
        ("su --login root", "deny"),
        ("chmod 777 file", "deny"),
        ("chmod -R 0777 directory", "deny"),
        ("./build/chmod -R 0777 directory", "deny"),
        ("chmod 644 777", "allow"),
        ("bash -lc 'rm -rf directory'", "allow"),
        ("/opt/tools/bash -lc 'id'", "allow"),
        ("bash --command=id", "allow"),
        ("bash -- -c", "allow"),
        ("echo --command=id", "allow"),
        ("exec /bin/rm -rf output", "allow"),
        ("command /bin/rm -rf output", "allow"),
        ("env /bin/rm -rf output", "allow"),
        ("/usr/bin/time /bin/rm -rf output", "allow"),
        ("VAR=x sudo id", "allow"),
        ("VAR+=x sudo id", "allow"),
        ("! sudo id", "allow"),
        ("time sudo id", "allow"),
        ("echo hi; sudo id", "deny"),
        ("ls -l sample.txt; rm -rf directory", "deny"),
        ("false || sudo id", "deny"),
        ("true || sudo id", "deny"),
        ("echo hi && chmod 777 file", "deny"),
        ("echo hi | sudo id", "deny"),
        ("echo hi |& sudo id", "deny"),
        ("echo hi & sudo id", "deny"),
        ("sudo id | cat", "deny"),
        ("printf hello | cat", "allow"),
        ("echo 'hi | sudo id &'", "allow"),
        ("ls sample; rm note; sudo id", "deny"),
        ("echo hi; rm --rec --for output", "deny"),
        ("echo hi; su --login root", "deny"),
        ('echo hi; rm -rf "$TARGET"', "deny"),
        ("echo 'hello; sudo id'", "allow"),
        ('echo "hello && rm -rf file"', "allow"),
        (r"echo hello\; sudo\ id", "allow"),
        ("echo ok; bash -c 'sudo id; rm file'", "allow"),
        ("echo ok; sudo() { echo no; }; sudo", "allow"),
        ("echo $(id)", "allow"),
    ],
)
def test_real_opa_consumes_actual_command_analysis(command, expected):
    response = evaluate_shell_policy(command)
    assert response["decision"] == expected
    assert response["allow"] == (expected == "allow")


@pytest.mark.parametrize("profile", ["strict-shell", "read-only-relaxed"])
def test_analysis_forwarding_does_not_select_local_bash_rules(profile):
    # Expanded facts are available, but these bundled profiles do not select
    # local-bash's sudo rule. OPA allow here still means continue to Council.
    response = evaluate_shell_policy("sudo id", profile=profile)
    assert response["decision"] == "allow"


@pytest.mark.parametrize(
    ("command", "denied", "expected"),
    [
        ("restricted-helper task", ["restricted-helper"], "deny"),
        ("/workspace/build/restricted-helper task", ["restricted-helper"], "deny"),
        ("./build/restricted-helper task", ["restricted-helper"], "deny"),
        ("restricted-helper task", [], "allow"),
        ("Restricted-helper task", ["restricted-helper"], "allow"),
        ("echo restricted-helper", ["restricted-helper"], "allow"),
        ("su user", ["su"], "deny"),
        ("nohup task", ["nohup"], "deny"),
        ("restricted-helper $TARGET", ["restricted-helper"], "deny"),
        ("restricted-helper 'unterminated", ["restricted-helper"], "deny"),
        ("git status", ["restricted-helper"], "allow"),
        ("echo ready; restricted-helper task", ["restricted-helper"], "deny"),
        ("echo ready && /custom/build/restricted-helper task", ["restricted-helper"], "deny"),
        ("echo ready | restricted-helper task", ["restricted-helper"], "deny"),
        ("echo ready |& restricted-helper task", ["restricted-helper"], "deny"),
        ("echo ready & restricted-helper task", ["restricted-helper"], "deny"),
        ("echo 'ready; restricted-helper task'", ["restricted-helper"], "allow"),
    ],
)
def test_real_opa_configured_prohibitions_precede_review(command, denied, expected):
    response = evaluate_shell_policy(command, denied)
    assert response["decision"] == expected
    assert response["allow"] == (expected == "allow")
    if expected == "deny":
        assert any("configured shell policy" in reason for reason in response["reasons"])


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ['rm -rf "$TARGET"', "chmod 777 demo.txt", "sudo id"])
async def test_agent_receives_guidance_for_policy_denial(tmp_path, monkeypatch, command):
    response = evaluate_shell_policy(command)
    service = make_opa_service(tmp_path)
    service._opa_client = RecordingOPAClient(parse_opa_decision({"result": response}))

    async def unexpected(*args, **kwargs):
        pytest.fail("A policy denial must not reach model review")

    monkeypatch.setattr(service, "_run_code_review", unexpected)
    monkeypatch.setattr(service, "_run_pre_council_filter", unexpected)
    result = await service.authorize(_request())
    assert result.status == "denied"
    assert result.writ is None
    assert set(response["guidance"]).issubset(result.guidance)
    # Preserve the actual policy reason without a second, generic prohibition.
    assert response["guidance"] == []
    assert set(response["reasons"]).issubset(result.guidance)
    # The shared Nomos response remains the single source of retry guidance.
    assert "Safer revisions within the user's authorized goal require fresh authorization" in (
        " ".join(result.guidance)
    )
    assert "repeat unchanged policy-denied requests" in " ".join(result.guidance)
    assert all(len(item) <= 320 for item in result.guidance)
    assert result.retryable is False


@pytest.mark.parametrize(
    "analysis", [{"fully_parsed": False}, {"supported": True}, {"supported": False}, {}]
)
def test_parse_completeness_alone_does_not_change_policy_outcome(analysis):
    response = evaluate_shell_policy("echo hello", analysis_override=analysis)
    assert response["decision"] == "allow"
    assert response["allow"] is True
    assert response["guidance"] == []


@pytest.mark.asyncio
async def test_local_bash_denial_audit_omits_actual_arguments_in_legacy_mode(tmp_path):
    """A pre-model denial remains auditable without persisting raw arguments."""
    service = make_opa_service(tmp_path)
    service.council.config.consolidated_review_audit = False
    service._settings.opa = OPAConfig(
        url="https://opa.example",
        forward_tool_arguments=True,
        policy_id="local-bash",
        shell_command_arguments={"shell.run": "command"},
    )
    service._opa_client = RecordingOPAClient(OPAPolicyDecision(allow=False, decision="deny"))
    result = await service.authorize(
        AuthorizeInput(
            agent_id="agent-1",
            council_id=service.council_id,
            tool_call=ToolCallRequest(
                tool_name="shell.run",
                subject="user-1",
                arguments={"command": "echo private-argument-marker"},
            ),
        )
    )
    assert result.status == "denied"
    assert result.writ is None
    ledger = service.council.ledger
    reviews = [
        entry
        for i in range(ledger.length())
        if (entry := ledger.get(i)).entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
    ]
    assert len(reviews) == 1
    assert reviews[0].payload["request_type"] == "authorize"
    assert reviews[0].payload["opa"]["decision"] == "deny"
    assert reviews[0].payload["chairman"] == {}
    assert reviews[0].payload["quorum"] == {}
    assert "private-argument-marker" not in json.dumps(reviews[0].payload)


@pytest.mark.parametrize("key", ["allow", "allowed"])
@pytest.mark.parametrize("allow", [True, False])
def test_legacy_boolean_result_accepts_null_optional_decision(key, allow):
    result = parse_opa_decision({"result": {key: allow, "decision": None}})
    assert result.allow is allow
    assert result == parse_opa_decision({"result": {key: allow}})


def test_null_decision_without_a_legacy_boolean_is_not_a_verdict():
    with pytest.raises(OPAEvaluationError):
        parse_opa_decision({"result": {"decision": None}})


def test_local_bash_marks_its_input_contract_without_expanding_other_profiles():
    intent = Intent.create(agent_id="agent", description="Read status", target_resource="status")
    config = OPAConfig(
        url="https://opa.example",
        policy_id="local-bash",
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
    )
    document = build_intent_filter_input(
        intent, request_type="authorize", authenticated=True, opa_config=config
    )
    assert document["council"]["opa_tool_input_version"] == 1
    assert "shell_analysis" not in document["intent"]
    ordinary = build_intent_filter_input(intent, request_type="authorize", authenticated=True)
    assert "opa_tool_input_version" not in ordinary["council"]


@pytest.mark.parametrize("allow", [True, False])
@pytest.mark.parametrize("key", ["allow", "allowed"])
@pytest.mark.parametrize(
    "extra",
    [
        {"decision": "blocked-by-custom-policy"},
        {"decision": "requires_human_approval"},
        {"decision": ["custom", "data"]},
        {"policy_decision": "custom"},
    ],
)
def test_unversioned_custom_fields_do_not_change_legacy_verdict(allow, key, extra):
    parsed = parse_opa_decision({"result": {key: allow, **extra}})
    assert parsed.allow is allow
    assert parsed.decision is None


@pytest.mark.parametrize("allow", [True, False])
def test_unversioned_primary_boolean_takes_precedence_over_custom_alias(allow):
    for secondary in (not allow, "custom", None):
        parsed = parse_opa_decision({"result": {"allow": allow, "allowed": secondary}})
        assert parsed.allow is allow


@pytest.mark.parametrize("version", [None, True, False, 0, 2, "1", 1.0, [], {}])
def test_unknown_or_malformed_result_versions_are_not_legacy(version):
    with pytest.raises(OPAEvaluationError, match="nomos_result_version"):
        parse_opa_decision(
            {
                "result": {
                    "nomos_result_version": version,
                    "decision": "allow",
                    "allow": True,
                }
            }
        )


@pytest.mark.parametrize("decision", [None])
def test_v1_requires_a_supported_explicit_decision(decision):
    with pytest.raises(OPAEvaluationError, match="decision"):
        parse_opa_decision(
            {
                "result": {
                    "nomos_result_version": 1,
                    "decision": decision,
                    "allow": False,
                }
            }
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_closed", [True, False])
@pytest.mark.parametrize("key", ["allow", "allowed"])
async def test_legacy_custom_denial_never_becomes_evaluation_fallback(
    tmp_path,
    monkeypatch,
    fail_closed,
    key,
):
    service = make_opa_service(tmp_path, fail_closed=fail_closed)
    client = OPAHttpClient(OPAConfig(url="https://opa.example"))

    async def post(input_doc):
        return {
            "result": {
                key: False,
                "decision": "blocked-by-custom-policy",
                "policy_decision": "application-specific",
                "reasons": ["Custom policy veto"],
            }
        }

    async def unexpected(*args, **kwargs):
        pytest.fail("A legacy policy denial must not reach model review")

    monkeypatch.setattr(client, "_post", post)
    service._opa_client = client
    monkeypatch.setattr(service, "_run_code_review", unexpected)
    monkeypatch.setattr(service, "_run_pre_council_filter", unexpected)
    result = await service.authorize(_request())
    assert result.status == "denied"
    assert result.writ is None
    assert result.opa_evaluation.state == "evaluated"
    assert "Custom policy veto" in result.error


def test_legacy_executable_path_correction_keeps_specific_remediation():
    """A denial may require a corrected proposal without forbidding its purpose."""
    config = OPAConfig(
        url="https://opa.example",
        policy_id="local-bash",
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
    )
    responses = []
    for command in ("git status", "/usr/bin/git status"):
        intent = Intent.create(
            agent_id="agent-1",
            description="Inspect the repository status",
            target_resource="/workspace/project",
            command=command,
            working_directory="/workspace/project",
            justification="Inspect repository state",
        )
        document = build_intent_filter_input(
            intent,
            request_type="authorize",
            authenticated=True,
            opa_config=config,
        )
        responses.append(evaluate_policy_input(document))
    denied, revised = responses
    assert denied["decision"] == "deny"
    assert denied["allow"] is False
    assert any("absolute path" in reason for reason in denied["reasons"])
    assert denied["guidance"] == ["Use absolute executable paths for every shell command segment."]
    assert revised["decision"] == "allow"
    assert revised["allow"] is True
    assert revised["reasons"] == []
    assert revised["guidance"] == []


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("chmod --reference=template 777", "allow"),
        ("chmod --reference=template 0777", "allow"),
        ("chmod --reference template 777", "allow"),
        ("chmod --reference 777 target", "allow"),
        ("chmod --reference 0777 target", "allow"),
        ("chmod -R --reference=template 777", "allow"),
        ("/usr/bin/chmod --reference=template 777", "allow"),
        ("./build/chmod --reference=template 777", "allow"),
        ("chmod --reference=template -- 777", "allow"),
        ("chmod 777 target --reference=template", "deny"),
        ("chmod 777 target --reference template", "deny"),
        ("chmod 777 file", "deny"),
        ("chmod 0777 file", "deny"),
        ("chmod -R 0777 directory", "deny"),
        ("chmod 777 -- --reference=template", "deny"),
        ("chmod -- 777 --reference=template", "deny"),
        ("chmod -R 0777 -- --reference template", "deny"),
        ("chmod --reference=template 777; chmod 777 target", "deny"),
        ("chmod 777 target; chmod --reference=template 777", "deny"),
    ],
)
def test_chmod_reference_mode_is_distinct_from_numeric_permissions(command, expected):
    """Reference mode avoids only the numeric-mode veto, not other policy checks."""
    response = evaluate_shell_policy(command)
    assert response["decision"] == expected
    assert response["allow"] is (expected == "allow")
    reason = "World-writable executable permissions are forbidden."
    assert (reason in response["reasons"]) is (expected == "deny")


def test_configured_command_veto_still_applies_to_chmod_reference_mode():
    response = evaluate_shell_policy("chmod --reference=template 777", ["chmod"])
    assert response["decision"] == "deny"
    assert response["allow"] is False
    assert any("configured shell policy" in reason for reason in response["reasons"])
