# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Bash parser can supply additional policy facts without granting fast-path eligibility."""

import asyncio
import json
import os
import subprocess
import sys
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from nomos.config import settings
from nomos.config.settings import OPAConfig
from nomos.level_0.types import Intent, ToolCallRequest
from nomos.level_0.types.tool_definition import TrustedToolReviewContext
from nomos.opa import shell_parser, shell_parser_worker
from nomos.opa.shell_parser import ShellParser, ShellParserResult
from nomos.opa.shell_parser_worker import MAX_COMMANDS, READY, make_parser, parse_literal_commands
from tests.opa_test_support import RecordingOPAClient, evaluate_policy_input, make_opa_service

CONDITIONAL = "if [ -n sample ]; then printf 'checking'; fi; rm -- fixture.txt"


@pytest.mark.parametrize(
    ("platform", "policy_id", "enabled", "override", "expected"),
    [
        ("linux", "local-bash", True, {}, True),
        ("linux", "local-bash", True, {"shell_parser_fallback": False}, False),
        ("linux", "local-bash", False, {}, False),
        ("linux", "strict-shell", True, {}, False),
        ("linux", "custom-policy", True, {}, False),
        ("darwin", "local-bash", True, {}, False),
        ("win32", "local-bash", True, {}, False),
    ],
)
def test_fallback_defaults_to_enabled_only_for_active_linux_local_bash(
    monkeypatch, platform, policy_id, enabled, override, expected
):
    monkeypatch.setattr(settings, "sys", SimpleNamespace(platform=platform))
    config = OPAConfig(
        enabled=enabled,
        url="https://opa.example",
        policy_id=policy_id,
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
        **override,
    )
    assert config.shell_parser_fallback is expected


@pytest.mark.parametrize(("policy_id", "enabled"), [("strict-shell", True), ("local-bash", False)])
def test_explicit_fallback_requires_enabled_local_bash(policy_id, enabled):
    with pytest.raises(ValidationError, match="requires enabled OPA with policy_id local-bash"):
        OPAConfig(
            enabled=enabled,
            policy_id=policy_id,
            url="https://opa.example",
            forward_tool_arguments=True,
            shell_command_arguments={"shell.run": "command"},
            shell_parser_fallback=True,
        )


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_explicit_fallback_requires_linux(monkeypatch, platform):
    monkeypatch.setattr(settings, "sys", SimpleNamespace(platform=platform))
    with pytest.raises(ValidationError, match="shell_parser_fallback requires Linux"):
        OPAConfig(
            policy_id="local-bash",
            url="https://opa.example",
            forward_tool_arguments=True,
            shell_command_arguments={"shell.run": "command"},
            shell_parser_fallback=True,
        )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (CONDITIONAL, ["printf", "rm"]),
        ("(echo one; printf two)", ["echo", "printf"]),
        ("printf '%s' 'rm example'", ["printf"]),
        ("bash -c 'printf sample'", ["bash", "printf"]),
        ('/bin/bash -lc "printf sample"', ["bash", "printf"]),
        ("bash -cl 'printf sample'", ["bash", "printf"]),
        ("bash -c -- 'printf sample'", ["bash"]),
        ("bash -c 'if true; then'", ["bash"]),
        ('bash -c "$SCRIPT"', []),
        ("""bash -c 'bash -c "printf sample"'""", ["bash", "bash"]),
        ("sample() { printf example; }; echo finished", ["echo"]),
        ("if [ -n sample ]; then printf", []),
    ],
)
def test_fallback_extracts_only_supported_literal_command_nodes(text, expected):
    result = parse_literal_commands(make_parser(), text)
    assert [command["name"] for command in result.commands] == expected
    assert not result.limit_exceeded


@pytest.mark.parametrize(
    ("command", "retained"),
    [("(first_fixture; second_fixture)", "first_fixture"), ("bash -c 'printf sample'", "bash")],
)
def test_command_limit_preserves_collected_facts(monkeypatch, command, retained):
    monkeypatch.setattr(shell_parser_worker, "MAX_COMMANDS", 1)
    result = parse_literal_commands(make_parser(), command)
    assert result.limit_exceeded
    assert [item["name"] for item in result.commands] == [retained]


def test_node_limit_is_distinct_from_unsupported_syntax(monkeypatch):
    monkeypatch.setattr(shell_parser_worker, "MAX_NODES", 1)
    result = parse_literal_commands(make_parser(), "(first_fixture; second_fixture)")
    assert result.limit_exceeded
    assert result.commands == []


@pytest.mark.asyncio
async def test_bounded_worker_reply_delivers_retained_fact_and_trusted_tool_to_opa(
    tmp_path, monkeypatch
):
    command = "if [ -n fixture ]; then rm -- 'café.txt'; printf done; fi"
    fact = {"executable": "rm", "name": "rm", "argv": ["--", "café.txt"]}
    expected_reply = (
        json.dumps({"commands": [fact], "limit_exceeded": True, "parse_ms": 0.0}).encode() + b"\n"
    )
    payload = json.dumps(command).encode() + b"\n"
    assert len(payload) < len(expected_reply)
    full = parse_literal_commands(make_parser(), command)
    assert [item["name"] for item in full.commands] == ["rm", "printf"]
    assert not full.limit_exceeded

    output = BytesIO()
    monkeypatch.setattr(shell_parser_worker, "MAX_MESSAGE_BYTES", len(expected_reply))
    monkeypatch.setattr(shell_parser_worker, "_restrict_process", lambda: None)
    monkeypatch.setattr(shell_parser_worker, "time", SimpleNamespace(perf_counter=lambda: 0.0))
    monkeypatch.setattr(
        shell_parser_worker,
        "sys",
        SimpleNamespace(
            stdin=SimpleNamespace(buffer=BytesIO(payload)), stdout=SimpleNamespace(buffer=output)
        ),
    )
    shell_parser_worker.main()
    output.seek(0)
    assert output.readline() == READY
    reply = output.readline()
    assert reply == expected_reply
    result = shell_parser._read_result(reply)
    assert result.outcome == "limit_exceeded"

    monkeypatch.setattr(settings, "sys", SimpleNamespace(platform="linux"))
    svc = make_opa_service(tmp_path)
    svc._settings.opa = OPAConfig(
        url="https://opa.example",
        policy_id="local-bash",
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
    )
    opa = RecordingOPAClient()
    svc._opa_client = opa
    svc._shell_parser = AsyncMock(spec=ShellParser)
    svc._shell_parser.analyze.return_value = result
    material = ToolCallRequest(
        tool_name="shell.run", arguments={"command": command}, subject="user"
    )
    definition = {
        "name": material.tool_name,
        "description": "Run a command in the workspace",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
    }
    intent = Intent.create(
        agent_id="agent",
        council_id=svc.council_id,
        description="Remove a disposable fixture",
        target_resource="café.txt",
        command_type="api",
        operation=material.to_operation(),
    )
    intent._tool_review_material = material
    intent._trusted_tool_context = TrustedToolReviewContext(
        council_id=svc.council_id,
        catalog_json=json.dumps([definition]),
        matched_tool_name=material.tool_name,
        arguments_json=material.canonical_arguments().decode(),
        operation=material.to_operation(),
    )
    stages: dict[str, float] = {}
    await svc._evaluate_opa_filter(
        intent,
        request_type="authorize",
        authenticated=True,
        agent_permissions=set(),
        agent_councils=set(),
        required_permissions=set(),
        stages=stages,
    )
    (document,) = opa.calls
    assert document["intent"]["shell_analysis"]["commands"] == [fact]
    assert document["intent"]["shell_analysis"]["fully_parsed"] is False
    assert document["council"]["tools"] == [definition]
    assert document["intent"]["tool_definition"] == definition
    assert stages["shell_analysis"] >= 0
    assert stages["shell_parser_fallback_limit_exceeded"] >= 0
    if os.environ.get("NOMOS_TEST_OPA_BINARY"):
        assert evaluate_policy_input(document)["decision"] == "requires_human_approval"


@pytest.mark.asyncio
async def test_input_limit_is_reported_without_launching_worker():
    parser = ShellParser()
    oversized_input = "é" * (shell_parser_worker.MAX_INPUT_BYTES // 2 + 1)
    assert (await parser.analyze(oversized_input)).outcome == "limit_exceeded"
    assert parser._startup is None


@pytest.mark.skipif(sys.platform != "linux", reason="the subprocess requires Linux seccomp")
@pytest.mark.asyncio
async def test_fallback_reuses_restricted_subprocess(monkeypatch):
    monkeypatch.setattr(shell_parser, "PARSE_TIMEOUT_SECONDS", 5.0)
    parser = ShellParser()
    await parser.start()
    try:
        assert parser._process is not None
        process = parser._process
        first = await parser.analyze(CONDITIONAL)
        second = await parser.analyze("(echo finished)")
        inline = await parser.analyze("bash -c 'printf sample'")
        limited = await parser.analyze("(" + ";".join(["echo"] * (MAX_COMMANDS + 1)) + ")")
        assert first.outcome == second.outcome == inline.outcome == "parsed"
        assert [item["name"] for item in inline.commands] == ["bash", "printf"]
        assert limited.outcome == "limit_exceeded"
        assert len(limited.commands) == MAX_COMMANDS
        assert first.commands[-1]["argv"] == ["--", "fixture.txt"]
        assert first.parse_ms is not None and first.parse_ms >= 0
        assert parser._process is process
    finally:
        await parser.aclose()
    assert process.returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", ["parsed", "limit_exceeded", "timeout", "disabled"])
@pytest.mark.parametrize(
    ("command", "needs_fallback", "complete", "expected_name", "policy_decision"),
    [
        (CONDITIONAL, True, False, "rm", "requires_human_approval"),
        ("rm -- fixture.txt", False, True, "rm", "requires_human_approval"),
        ("bash -c 'printf inline_marker'", True, False, "printf", "deny"),
        ("timeout 5 openssl version", False, True, "openssl", "deny"),
        ("/usr/bin/timeout 0.5s /usr/bin/openssl version", False, True, "openssl", "deny"),
        ("timeout 5 rm -- fixture.txt", False, True, "rm", "requires_human_approval"),
        ("if [ -n sample ]; then timeout 5 openssl version; fi", True, False, "openssl", "deny"),
        (r"timeout 5 printf '%s\n' openssl", False, True, "printf", "allow"),
        ("timeout --foreground 5 true", False, False, "timeout", "allow"),
        ("timeout 5 bash -c 'echo openssl'", False, False, "bash", "allow"),
    ],
)
async def test_policy_receives_fallback_facts_and_timings(
    tmp_path,
    monkeypatch,
    fallback,
    command,
    needs_fallback,
    complete,
    expected_name,
    policy_decision,
):
    monkeypatch.setattr(settings, "sys", SimpleNamespace(platform="linux"))
    svc = make_opa_service(tmp_path)
    svc._settings.opa = OPAConfig(
        url="https://opa.example",
        policy_id="local-bash",
        forward_tool_arguments=True,
        shell_command_arguments={"shell.run": "command"},
        shell_parser_fallback=fallback != "disabled",
        denied_shell_commands=["openssl", "printf"]
        if command.startswith("bash -c")
        else ["openssl"],
    )
    svc._opa_client = RecordingOPAClient()
    got_facts = fallback in {"parsed", "limit_exceeded"}
    commands = parse_literal_commands(make_parser(), command).commands if got_facts else []
    parser = AsyncMock(spec=ShellParser)
    parser.analyze.return_value = ShellParserResult(
        fallback, commands, 0.043 if got_facts else None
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
    attempted = needs_fallback and fallback != "disabled"
    assert parser.analyze.await_count == int(attempted)
    assert stages["shell_analysis"] >= 0
    assert ("shell_parser_fallback" in stages) is attempted
    assert (f"shell_parser_fallback_{fallback}" in stages) is attempted
    assert ("shell_parser_parse" in stages) is (attempted and got_facts)
    assert intent._opa_shell_analysis_complete is complete
    assert analysis["fully_parsed"] is complete
    expected_fact = not needs_fallback or (attempted and got_facts)
    assert any(item["name"] == expected_name for item in analysis["commands"]) is expected_fact
    if os.environ.get("NOMOS_TEST_OPA_BINARY"):
        assert evaluate_policy_input(document)["decision"] == (
            policy_decision if expected_fact else "allow"
        )


@pytest.mark.asyncio
async def test_fallback_timeout_retires_child_and_busy_call_skips(monkeypatch):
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


LITERAL_FACT = {"executable": "printf", "name": "printf", "argv": ["hello"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_reply",
    [
        {"commands": [], "parse_ms": 1, "extra": True},
        {"commands": [{**LITERAL_FACT, "name": "wrong"}], "parse_ms": 1},
        {"commands": [{**LITERAL_FACT, "argv": [7]}], "parse_ms": 1},
        {"commands": [LITERAL_FACT], "parse_ms": 1001},
        {"commands": [LITERAL_FACT] * (MAX_COMMANDS + 1), "parse_ms": 1},
        {"commands": [], "parse_ms": 1, "limit_exceeded": "true"},
    ],
)
async def test_invalid_child_reply_retires_process(bad_reply):
    parser = ShellParser()
    process = Mock(returncode=None)
    process.stdin.drain = AsyncMock()
    process.stdout.readuntil = AsyncMock(
        return_value=json.dumps({"limit_exceeded": False, **bad_reply}).encode() + b"\n"
    )
    process.wait = AsyncMock()
    parser._process = process
    try:
        assert (await parser.analyze(CONDITIONAL)).outcome == "error"
        assert parser._process is None
        process.kill.assert_called_once()
    finally:
        await parser.aclose()


@pytest.mark.asyncio
async def test_closed_child_pipe_recovers_after_backoff(monkeypatch):
    parser = ShellParser()
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(shell_parser, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(
        shell_parser, "sys", SimpleNamespace(platform="linux", executable=sys.executable)
    )
    old_process = Mock(returncode=None)
    old_process.stdin.drain = AsyncMock()
    old_process.stdout.readuntil = AsyncMock(side_effect=asyncio.IncompleteReadError(b"", None))
    parser._process = old_process
    replacement = Mock(returncode=None)
    replacement.stdout.readuntil = AsyncMock(return_value=READY)
    replacement.wait = AsyncMock()
    launch = AsyncMock(return_value=replacement)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    try:
        assert (await parser.analyze(CONDITIONAL)).outcome == "error"
        old_process.kill.assert_called_once()
        old_process.returncode = 1
        assert (await parser.analyze(CONDITIONAL)).outcome == "unavailable"
        launch.assert_not_awaited()

        clock.return_value = shell_parser.RESTART_DELAY_SECONDS
        await parser.start()
        launch.assert_awaited_once()
        assert parser._process is replacement
    finally:
        await parser.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["invalid_ready", "child_exited", "spawn_failed"])
async def test_failed_start_warns_and_keeps_backoff(monkeypatch, caplog, failure):
    parser = ShellParser()
    process = Mock(returncode=None)
    process.wait = AsyncMock()
    read = AsyncMock(return_value=b"unrecognized startup message\n")
    launch = AsyncMock(return_value=process)
    if failure == "child_exited":
        read = AsyncMock(side_effect=asyncio.IncompleteReadError(b"", None))
    if failure == "spawn_failed":
        launch = AsyncMock(side_effect=OSError("private environment detail"))
    process.stdout.readuntil = read
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(
        shell_parser, "sys", SimpleNamespace(platform="linux", executable=sys.executable)
    )
    try:
        await parser.start()
        assert parser._process is None
        assert (await parser.analyze(CONDITIONAL)).outcome == "unavailable"
        launch.assert_awaited_once()
        assert "Bash parser helper failed to start" in caplog.text
        assert "libseccomp.so.2" in caplog.text
        assert "private environment detail" not in caplog.text
        assert "unrecognized startup message" not in caplog.text
        if failure != "spawn_failed":
            process.kill.assert_called_once()
    finally:
        await parser.aclose()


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
