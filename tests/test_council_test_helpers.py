# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Credential handling for MCP live probes."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SPEC = importlib.util.spec_from_file_location(
    "council_test_helpers", SCRIPTS / "council_test_helpers.py"
)
assert SPEC is not None
assert SPEC.loader is not None
helpers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helpers)


def test_probe_uses_agent_token_for_the_configured_endpoint(monkeypatch):
    monkeypatch.setenv("NOMOS_AUTH_TOKEN", "fixture-agent")
    monkeypatch.setattr(helpers, "MCP_URL", "http://localhost:9900/mcp")
    assert helpers.mcp_probe_headers("http://127.0.0.1:9900/mcp") == {
        "Authorization": "Bearer fixture-agent"
    }
    with pytest.raises(ValueError, match="intended Council endpoint"):
        helpers.mcp_probe_headers("https://different.example/mcp")


def test_probe_requires_a_token_and_supports_explicit_reader_credentials(monkeypatch):
    monkeypatch.delenv("NOMOS_AUTH_TOKEN", raising=False)
    with pytest.raises(ValueError, match="requires an agent account token"):
        helpers.mcp_probe_headers()
    assert helpers.mcp_probe_headers(agent_token="fixture-reader") == {
        "Authorization": "Bearer fixture-reader"
    }


@pytest.mark.parametrize("agent_token", [None, "fixture-agent"])
def test_probe_requires_https_for_remote_council(monkeypatch, agent_token):
    monkeypatch.setattr(helpers, "MCP_URL", "http://council.example.net/mcp")
    monkeypatch.setenv("NOMOS_AUTH_TOKEN", "fixture-agent")
    with pytest.raises(ValueError, match="Use HTTPS for a remote Council endpoint"):
        helpers.mcp_probe_headers(agent_token=agent_token)


def test_every_script_mcp_client_uses_an_auth_header_helper() -> None:
    """Live probes must select credentials before opening an MCP session."""
    header_helpers = {"mcp_probe_headers"}
    bare: list[str] = []
    for script in sorted(SCRIPTS.rglob("*.py")):
        tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "streamablehttp_client"
            ):
                continue
            if not any(
                arg.arg == "headers"
                and isinstance(arg.value, ast.Call)
                and isinstance(arg.value.func, ast.Name)
                and arg.value.func.id in header_helpers
                for arg in node.keywords
            ):
                bare.append(f"{script.relative_to(ROOT)}:{node.lineno}")
    assert not bare, f"MCP client calls without an auth header helper: {bare}"
