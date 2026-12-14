# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Bash parser can supply additional policy facts without granting fast-path eligibility."""

import asyncio
import os
import subprocess
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from nomos.config.settings import OPAConfig
from nomos.level_0.types import Intent, ToolCallRequest
from nomos.opa.shell_parser import ShellParser, ShellParserResult
from nomos.opa.shell_parser_worker import make_parser, parse_literal_commands
from tests.opa_test_support import RecordingOPAClient, evaluate_policy_input, make_opa_service

CONDITIONAL = "if [ -n sample ]; then printf 'checking'; fi; rm -- fixture.txt"


@pytest.mark.parametrize(
    ("policy_id", "enabled", "override", "expected"),
    [
        ("local-bash", True, {}, True),
        ("local-bash", True, {"shell_parser_fallback": False}, False),
        ("local-bash", False, {}, False),
        ("strict-shell", True, {}, False),
        ("custom-policy", True, {}, False),
    ],
)
def test_fallback_defaults_to_enabled_only_for_active_local_bash(
    policy_id, enabled, override, expected
):
    config = OPAConfig(
        enabled=enabled,
        url="https://opa.example",
        policy_id=policy_id,
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
        **override,
    )
    assert config.shell_parser_fallback is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (CONDITIONAL, ["printf", "rm"]),
        ("(echo one; printf two)", ["echo", "printf"]),
        ("printf '%s' 'rm example'", ["printf"]),
        ("sample() { printf example; }; echo finished", ["echo"]),
        ("if [ -n sample ]; then printf", None),
    ],
)
def test_fallback_extracts_only_supported_literal_command_nodes(text, expected):
    commands = parse_literal_commands(make_parser(), text)
    assert (None if commands is None else [command["name"] for command in commands]) == expected


@pytest.mark.skipif(sys.platform != "linux", reason="the subprocess requires Linux seccomp")
@pytest.mark.asyncio
async def test_fallback_reuses_restricted_subprocess():
    parser = ShellParser()
    await parser.start()
    try:
        assert parser._process is not None
        process = parser._process
        first = await parser.analyze(CONDITIONAL)
        second = await parser.analyze("(echo finished)")
        assert first.outcome == second.outcome == "parsed"
        assert first.commands[-1]["argv"] == ["--", "fixture.txt"]
        assert first.parse_ms is not None and first.parse_ms >= 0
        assert parser._process is process
    finally:
        await parser.aclose()
    assert process.returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", ["parsed", "timeout", "disabled"])
@pytest.mark.parametrize("command", [CONDITIONAL, "rm -- fixture.txt"])
async def test_policy_receives_fallback_facts_and_timings(tmp_path, fallback, command):
    svc = make_opa_service(tmp_path)
    svc._settings.opa = OPAConfig(
        url="https://opa.example",
        policy_id="local-bash",
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
        shell_parser_fallback=fallback != "disabled",
    )
    svc._opa_client = RecordingOPAClient()
    commands = parse_literal_commands(make_parser(), command) if fallback == "parsed" else []
    assert commands is not None
    parser = AsyncMock(spec=ShellParser)
    parser.analyze.return_value = ShellParserResult(
        fallback, commands, 0.043 if fallback == "parsed" else None
    )
    if fallback != "disabled":
        svc._shell_parser = parser

    material = ToolCallRequest(
        tool_name="shell.run", arguments={"command": command}, subject="user"
    )
    intent = Intent.create(
        agent_id="agent",
        description="Remove a test fixture",
        target_resource="fixture.txt",
        command_type="api",
        operation=material.to_operation(),
    )
    intent._tool_review_material = material
    stages = {}
    await svc._evaluate_opa_filter(
        intent,
        request_type="authorize",
        authenticated=True,
        agent_permissions=set(),
        agent_councils=set(),
        required_permissions=set(),
        stages=stages,
    )
    document = svc._opa_client.calls[0]
    analysis = document["intent"]["shell_analysis"]
    simple = command != CONDITIONAL
    attempted = not simple and fallback != "disabled"
    assert parser.analyze.await_count == int(attempted)
    assert stages["shell_analysis"] >= 0
    assert ("shell_parser_fallback" in stages) is attempted
    assert ("shell_parser_parse" in stages) is (attempted and fallback == "parsed")
    assert intent._opa_shell_analysis_complete is simple
    assert analysis["fully_parsed"] is simple
    expected_review = simple or fallback == "parsed"
    assert any(item["name"] == "rm" for item in analysis["commands"]) is expected_review
    if expected_review and os.environ.get("NOMOS_TEST_OPA_BINARY"):
        assert evaluate_policy_input(document)["decision"] == "requires_human_approval"


@pytest.mark.asyncio
async def test_fallback_timeout_retires_child_and_busy_call_skips(monkeypatch):
    from nomos.opa import shell_parser

    parser = ShellParser()
    reading = asyncio.Event()

    async def wait_for_response(_):
        reading.set()
        await asyncio.Future()

    process = Mock(returncode=None)
    process.stdin.drain = AsyncMock()
    process.stdout.readuntil = wait_for_response
    process.wait = AsyncMock()
    parser._process = process
    monkeypatch.setattr(shell_parser, "PARSE_TIMEOUT_SECONDS", 0.05)
    pending = asyncio.create_task(parser.analyze(CONDITIONAL))
    await reading.wait()
    assert (await parser.analyze(CONDITIONAL)).outcome == "busy"
    assert (await pending).outcome == "timeout"
    process.kill.assert_called_once()
    assert (await parser.analyze(CONDITIONAL)).outcome == "unavailable"
    await parser.aclose()
    process.wait.assert_awaited_once()


@pytest.mark.skipif(sys.platform != "linux", reason="the subprocess requires Linux seccomp")
def test_seccomp_blocks_file_and_socket_creation():
    # Import modules before applying the same filter used by the worker.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import socket
from nomos.opa.shell_parser_worker import _restrict_process
_restrict_process()
for try_io in (lambda: open('/dev/null', 'rb'), socket.socket):
    try:
        try_io()
    except PermissionError:
        pass
    else:
        raise AssertionError('sandbox allowed external I/O')
""",
        ],
        check=True,
        timeout=5,
    )


def test_submillisecond_shell_timing_is_preserved_in_telemetry(tmp_path):
    svc = make_opa_service(tmp_path)
    svc._telemetry.publish_later = Mock()
    svc._publish_latency(
        tool="council_authorize",
        intent_id="intent-test",
        outcome="requires_human_approval",
        stages={
            "shell_analysis": 0.03452,
            "shell_parser_fallback": 0.0402,
            "shell_parser_parse": 0.0162,
            "opa": 1.24,
        },
        actors=[],
    )
    assert svc._telemetry.publish_later.call_args.args[0]["stages"] == {
        "shell_analysis": 0.035,
        "shell_parser_fallback": 0.04,
        "shell_parser_parse": 0.016,
        "opa": 1.2,
    }
