# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import subprocess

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
