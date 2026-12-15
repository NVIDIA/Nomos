# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import subprocess

import pytest

from scripts import run_test_suite


def test_live_mcp_detection_checks_the_gateway_port(monkeypatch) -> None:
    calls = []

    def http_ok(url):
        calls.append(url)
        return url == "http://127.0.0.1:19900/healthz"

    monkeypatch.setattr(run_test_suite, "_http_ok", http_ok)
    monkeypatch.setattr(run_test_suite, "_tcp_hint_ok", lambda *_: False)
    unavailable = {}
    run_test_suite._set_default_live_env(unavailable)
    assert "NOMOS_MCP_LIVE_URL" not in unavailable

    env = {"COUNCIL_GATEWAY_PORT": "19900"}
    run_test_suite._set_default_live_env(env)
    assert env["NOMOS_MCP_LIVE_URL"] == "http://127.0.0.1:19900/mcp"
    assert calls == ["http://127.0.0.1:9900/healthz", "http://127.0.0.1:19900/healthz"]


@pytest.mark.parametrize("suite_name", ["mcp-live", "smoke-script"])
def test_mcp_suites_run_with_gateway_and_without_monitor(monkeypatch, tmp_path, suite_name) -> None:
    gateway_url = "http://127.0.0.1:19900"
    monkeypatch.setattr(run_test_suite, "_http_ok", lambda url: url == f"{gateway_url}/healthz")
    monkeypatch.setattr(run_test_suite, "_tcp_hint_ok", lambda *_: False)

    def run(command, **kwargs):
        assert kwargs["env"]["NOMOS_MCP_LIVE_URL"] == f"{gateway_url}/mcp"
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(run_test_suite.subprocess, "run", run)
    env = {
        "COUNCIL_GATEWAY_PORT": "19900",
        "NOMOS_AUTH_TOKEN": "fixture-agent",
        "NOMOS_COUNCIL_MANAGEMENT_TOKEN": "fixture-management",
    }
    run_test_suite._set_default_live_env(env)
    result = run_test_suite._run_suite(
        run_test_suite.SUITES[suite_name],
        env=env,
        junit_dir=tmp_path,
        timeout=1,
        require_deployed=False,
    )

    assert result.status == "passed"


@pytest.mark.parametrize("require_deployed,status", [(False, "skipped"), (True, "failed")])
def test_mcp_suite_reports_missing_bearer_before_launch(
    tmp_path, monkeypatch, capsys, require_deployed, status
) -> None:
    monkeypatch.setattr(
        run_test_suite.subprocess,
        "run",
        lambda *a, **kw: pytest.fail("suite started without a token"),
    )
    result = run_test_suite._run_suite(
        run_test_suite.SUITES["mcp-live"],
        env={
            "NOMOS_MCP_LIVE_URL": "http://127.0.0.1:9900/mcp",
            "NOMOS_COUNCIL_MANAGEMENT_TOKEN": "fixture-management",
        },
        junit_dir=tmp_path,
        timeout=1,
        require_deployed=require_deployed,
    )

    assert result.status == status
    assert result.reason == "missing NOMOS_AUTH_TOKEN"
    stderr = capsys.readouterr().err
    assert ("missing NOMOS_AUTH_TOKEN" in stderr) is require_deployed


def test_integration_suite_references_existing_test_files() -> None:
    tests = run_test_suite.SUITES["integration"].command[3:]
    assert tests
    assert all(
        (run_test_suite.ROOT / path).is_file() for path in tests if path.startswith("tests/")
    )


def test_run_suite_decodes_timeout_output(monkeypatch, tmp_path) -> None:
    spec = run_test_suite.SuiteSpec(
        key="timeout",
        label="Timeout",
        kind="script",
        command=["timeout-command"],
        components=(),
        description="Timeout test",
    )

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd=["timeout-command"],
            timeout=1,
            output=b"partial stdout",
            stderr=b"partial stderr",
        )

    monkeypatch.setattr(run_test_suite.subprocess, "run", timeout)

    result = run_test_suite._run_suite(
        spec,
        env={},
        junit_dir=tmp_path,
        timeout=1,
        require_deployed=False,
    )

    assert result.status == "failed"
    assert result.reason == "timeout"
    assert result.stdout == "partial stdout"
    assert result.stderr == "partial stderr"
    assert "partial stdout\npartial stderr" in run_test_suite._output_block(result)


def test_run_suite_handles_timeout_without_output(monkeypatch, tmp_path) -> None:
    spec = run_test_suite.SuiteSpec(
        key="timeout",
        label="Timeout",
        kind="script",
        command=["timeout-command"],
        components=(),
        description="Timeout test",
    )

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd=["timeout-command"],
            timeout=1,
            output=None,
            stderr=None,
        )

    monkeypatch.setattr(run_test_suite.subprocess, "run", timeout)

    result = run_test_suite._run_suite(
        spec,
        env={},
        junit_dir=tmp_path,
        timeout=1,
        require_deployed=False,
    )

    assert result.stdout == ""
    assert result.stderr == "Timed out after 1s"
    assert "Timed out after 1s" in run_test_suite._output_block(result)


def test_component_matrix_labels_align_with_integration_suite() -> None:
    assert "MCP server" in run_test_suite.COMPONENTS
    assert "MCP server" in run_test_suite.SUITES["integration"].components
    assert "NAT/MCP" not in run_test_suite.COMPONENTS
