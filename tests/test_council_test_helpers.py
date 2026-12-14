# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared live-probe helpers under scripts/ -- the monitor /mcp proxy Bearer in particular."""

from __future__ import annotations

import importlib.util
import re
import runpy
import sys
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
    monkeypatch.delenv("NOMOS_MCP_TARGET", raising=False)
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", " proxy-secret ")  # pragma: allowlist secret
    expected = {"Authorization": "Bearer proxy-secret"}  # pragma: allowlist secret
    assert helpers.proxy_headers() == expected


@pytest.mark.parametrize("value", [None, "", "   "])
def test_proxy_headers_requires_token_for_the_gateway(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    """A missing gateway credential fails before attempting an authenticated probe."""
    monkeypatch.delenv("NOMOS_MCP_TARGET", raising=False)
    if value is None:
        monkeypatch.delenv("MONITOR_MCP_PROXY_TOKEN", raising=False)
    else:
        monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", value)
    with pytest.raises(ValueError, match="MONITOR_MCP_PROXY_TOKEN"):
        helpers.proxy_headers()


def test_proxy_headers_only_for_the_configured_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller-supplied URL elsewhere (test_council.py --url, a typo) gets no credential."""
    monkeypatch.delenv("NOMOS_MCP_TARGET", raising=False)
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "proxy-secret")  # pragma: allowlist secret
    monkeypatch.setattr(helpers, "MCP_URL", "http://localhost:9901/mcp")
    assert helpers.proxy_headers("http://localhost:9901/mcp")
    assert helpers.proxy_headers("http://127.0.0.1:9901/mcp")  # loopback alias, same endpoint
    assert helpers.proxy_headers("http://localhost:9901/other-path")  # same host:port
    assert helpers.proxy_headers("http://localhos:9901/mcp") == {}  # typo
    assert helpers.proxy_headers("http://localhost:9900/mcp") == {}  # other port
    assert helpers.proxy_headers("https://mcp.example.net/mcp") == {}  # other host
    assert helpers.proxy_headers("http://localhost/mcp") == {}  # default port != 9901


def test_proxy_headers_follows_the_configured_gateway_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOMOS_MCP_TARGET", raising=False)
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "proxy-secret")  # pragma: allowlist secret
    monkeypatch.setattr(helpers, "MCP_URL", "https://mcp.nomos.local/mcp")
    assert helpers.proxy_headers("https://mcp.nomos.local:443/mcp")
    assert helpers.proxy_headers() == {
        "Authorization": "Bearer proxy-secret"
    }  # pragma: allowlist secret
    assert helpers.proxy_headers("http://localhost:9901/mcp") == {}


@pytest.mark.parametrize("host", ["gateway.example.net", "loopback"])
def test_proxy_headers_rejects_remote_plaintext_gateway(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.delenv("NOMOS_MCP_TARGET", raising=False)
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "test-fixture")
    monkeypatch.setattr(helpers, "MCP_URL", f"http://{host}/mcp")
    with pytest.raises(ValueError, match="Use HTTPS for a remote Council Gateway"):
        helpers.proxy_headers()


@pytest.mark.parametrize("gateway_token_set", [False, True])
def test_direct_council_probe_omits_gateway_header_on_gateway_port(
    monkeypatch: pytest.MonkeyPatch, gateway_token_set: bool
) -> None:
    monkeypatch.setenv("NOMOS_MCP_TARGET", "direct")
    monkeypatch.setattr(helpers, "MCP_URL", "http://localhost:9900/mcp")
    monkeypatch.delenv("MONITOR_MCP_PROXY_TOKEN", raising=False)
    if gateway_token_set:
        monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "unused-fixture")

    assert helpers.proxy_headers("http://127.0.0.1:9900/mcp") == {}


@pytest.mark.parametrize(
    ("live_url", "gateway_url", "expect_gateway_bearer"),
    [
        ("http://127.0.0.1:19900/mcp", None, True),
        ("http://127.0.0.1:19900/mcp", "https://gateway.example.net/mcp", False),
        ("https://other.example.net/mcp", None, False),
    ],
)
def test_smoke_probe_headers_use_discovered_gateway_origin(
    monkeypatch: pytest.MonkeyPatch,
    live_url: str,
    gateway_url: str | None,
    expect_gateway_bearer: bool,
) -> None:
    monkeypatch.delenv("NOMOS_MCP_URL", raising=False)
    monkeypatch.delenv("NOMOS_COUNCIL_URL", raising=False)
    monkeypatch.delenv("NOMOS_MCP_TARGET", raising=False)
    monkeypatch.setenv("NOMOS_MCP_LIVE_URL", live_url)
    monkeypatch.setenv("COUNCIL_GATEWAY_PORT", "19900")
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "test-fixture")
    if gateway_url is not None:
        monkeypatch.setenv("NOMOS_MCP_URL", gateway_url)

    assert SPEC is not None and SPEC.loader is not None
    configured_helpers = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(configured_helpers)
    monkeypatch.setitem(sys.modules, "council_test_helpers", configured_helpers)
    smoke = runpy.run_path(str(SCRIPTS / "test_smoke.py"))

    assert smoke["MCP_URL"] == live_url
    expected = {"Authorization": "Bearer test-fixture"} if expect_gateway_bearer else {}
    assert smoke["proxy_headers"](smoke["MCP_URL"]) == expected


def test_every_script_mcp_client_authenticates_to_the_proxy() -> None:
    """Every live probe under scripts/ must send the proxy Bearer.

    The deploy scripts gate the monitor's /mcp proxy by default, so a bare
    streamablehttp_client(...) fails with 401 before any product behaviour runs.
    The pytest live suites and README were fixed one consumer at a time and
    test_smoke.py was missed; this scan makes the next miss a unit-test failure.
    """
    bare: list[str] = []
    for script in sorted(SCRIPTS.rglob("*.py")):
        text = script.read_text(encoding="utf-8")
        for match in re.finditer(r"streamablehttp_client\(", text):
            if "headers=proxy_headers(" not in _call_args(text, match.end()):
                line = text.count("\n", 0, match.start()) + 1
                bare.append(f"{script.relative_to(ROOT)}:{line}")
    assert not bare, f"MCP client calls without headers=proxy_headers(...): {bare}"


def _call_args(text: str, start: int) -> str:
    """Return the argument text of the call whose opening paren precedes `start`."""
    depth = 1
    for index in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[index], 0)
        if depth == 0:
            return text[start:index]
    raise AssertionError("unbalanced call")
