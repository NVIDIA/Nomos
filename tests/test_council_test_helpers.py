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


def test_proxy_headers_sends_bearer_when_token_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", " proxy-secret ")  # pragma: allowlist secret
    expected = {"Authorization": "Bearer proxy-secret"}  # pragma: allowlist secret
    assert helpers.proxy_headers() == expected


@pytest.mark.parametrize("value", [None, "", "   "])
def test_proxy_headers_empty_without_token(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    """An unauthenticated dev proxy keeps working: no header at all, not an empty Bearer."""
    if value is None:
        monkeypatch.delenv("MONITOR_MCP_PROXY_TOKEN", raising=False)
    else:
        monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", value)
    assert helpers.proxy_headers() == {}


def test_proxy_headers_only_for_the_configured_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller-supplied URL elsewhere (test_council.py --url, a typo) gets no credential."""
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "proxy-secret")  # pragma: allowlist secret
    monkeypatch.setattr(helpers, "MCP_URL", "http://localhost:9901/mcp")
    assert helpers.proxy_headers("http://localhost:9901/mcp")
    assert helpers.proxy_headers("http://127.0.0.1:9901/mcp")  # loopback alias, same endpoint
    assert helpers.proxy_headers("http://localhost:9901/other-path")  # same host:port
    assert helpers.proxy_headers("http://localhos:9901/mcp") == {}  # typo
    assert helpers.proxy_headers("http://localhost:9900/mcp") == {}  # other port
    assert helpers.proxy_headers("https://mcp.example.net/mcp") == {}  # other host
    assert helpers.proxy_headers("http://localhost/mcp") == {}  # default port != 9901


def test_proxy_headers_follows_the_configured_monitor_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "proxy-secret")  # pragma: allowlist secret
    monkeypatch.setattr(helpers, "MCP_URL", "https://mcp.nomos.local/mcp")
    assert helpers.proxy_headers("https://mcp.nomos.local:443/mcp")
    assert helpers.proxy_headers() == {
        "Authorization": "Bearer proxy-secret"
    }  # pragma: allowlist secret
    assert helpers.proxy_headers("http://localhost:9901/mcp") == {}


def test_agent_mode_uses_the_selected_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "fixture-proxy")
    url = helpers.MCP_URL
    assert helpers.mcp_probe_headers(url) == helpers.proxy_headers(url)
    assert helpers.mcp_probe_headers(url, agent_token="fixture-reader") == {
        "Authorization": "Bearer fixture-reader"
    }
    with pytest.raises(ValueError, match="requires an agent account token"):
        helpers.mcp_probe_headers(url, agent_token="")


def test_every_script_mcp_client_uses_an_auth_header_helper() -> None:
    """Live probes must select credentials before opening an MCP session."""
    header_helpers = {"proxy_headers", "mcp_probe_headers"}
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
