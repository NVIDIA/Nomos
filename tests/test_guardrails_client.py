# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Focused contract regressions for the optional prose-screen adapter."""

import asyncio
import gzip
import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import ValidationError

from nomos.config.settings import CouncilSettings, GuardrailsConfig
from nomos.guardrails import (
    GuardrailsEvaluationError,
    GuardrailsHttpClient,
    parse_screen_response,
)
from nomos_runtime import ServerTLSConfig, TLSConfigurationError
from scripts.generate_dev_mtls_pki import WORKLOADS, generate


def payload(text="safe prose", *, kind="input", stop=False):
    return {
        "guardrails": {
            "log": {
                "activated_rails": [
                    {
                        "type": kind,
                        "name": "synthetic input screen",
                        "stop": stop,
                        "decisions": ["stop"] if stop else [],
                        "executed_actions": [{"action_name": "synthetic_screen"}],
                    }
                ]
            }
        },
        "choices": [{"message": {"content": text}}],
    }


def test_guardrails_channels_from_environment(monkeypatch):
    monkeypatch.setenv("COUNCIL_GUARDRAILS_CHANNELS", "[description, context]")
    config = GuardrailsConfig.model_validate({"channels": "${COUNCIL_GUARDRAILS_CHANNELS}"})
    assert config.channels == ["description", "context"]


def test_defaults_and_independent_channels():
    a, b = CouncilSettings(), CouncilSettings()
    assert not a.guardrails.enabled
    assert a.guardrails.max_in_flight == 4
    a.guardrails.channels.clear()
    assert b.guardrails.channels


@pytest.mark.parametrize(
    "values",
    [
        {"mode": "invalid"},
        {"channels": []},
        {"channels": ["command"]},
        {"url": "http://"},
        # Synthetic credentials exercise URL rejection.
        {"url": "https://user:pass@example.test"},  # pragma: allowlist secret
        {"url": "https://example.test?token=opaque"},
        {"url": "https://example.test/#fragment"},
        {"timeout_ms": 0},
        {"max_input_bytes": 0},
        {"max_response_bytes": 4194305},
        {"max_in_flight": 65},
    ],
)
def test_invalid_settings(values):
    with pytest.raises(ValidationError):
        GuardrailsConfig(**values)


def test_clean_and_transformation():
    result = parse_screen_response(payload(), expected_text="safe prose")
    assert result.allow and not result.blocked and result.status == "clean"
    with pytest.raises(GuardrailsEvaluationError) as error:
        parse_screen_response(payload("changed"), expected_text="safe prose")
    assert error.value.reason_code == "transformed_response"


@pytest.mark.parametrize(
    "trace",
    [
        [],
        [{}],
        ["input"],
        [{"name": "unused"}],
        [
            {
                "type": "output",
                "name": "screen",
                "stop": False,
                "executed_actions": [{"action_name": "screen"}],
            }
        ],
        [
            {
                "type": "input",
                "name": "screen",
                "stop": "false",
                "executed_actions": [{"action_name": "screen"}],
            }
        ],
        [{"type": "input", "name": "screen", "stop": False, "executed_actions": []}],
    ],
)
def test_incomplete_trace_rejected(trace):
    data = payload()
    data["guardrails"]["log"]["activated_rails"] = trace
    with pytest.raises(GuardrailsEvaluationError) as error:
        parse_screen_response(data, expected_text="safe prose")
    assert error.value.reason_code == "invalid_response"


def test_block_is_fixed_local_text():
    marker = "USER_PRIVATE_MARKER"
    result = parse_screen_response(payload("NOMOS_SCREEN_BLOCKED " + marker, stop=True))
    assert result.blocked and not result.allow and result.status == "blocked"
    assert marker not in str(result.findings) + str(result.metadata)


def test_clean_echo_can_include_the_refusal_label():
    text = "The documented refusal label is NOMOS_SCREEN_BLOCKED."
    result = parse_screen_response(payload(text), expected_text=text)
    assert result.allow and not result.blocked and result.status == "clean"


def test_refusal_text_without_input_evidence_is_invalid():
    data = payload("NOMOS_SCREEN_BLOCKED")
    del data["guardrails"]
    with pytest.raises(GuardrailsEvaluationError) as error:
        parse_screen_response(data, expected_text="safe prose")
    assert error.value.reason_code == "invalid_response"


def test_error_message_does_not_echo_remote_data():
    error = GuardrailsEvaluationError("USER_PRIVATE_MARKER", reason_code="unknown_code")
    assert error.reason_code == "evaluation_error"
    assert "USER_PRIVATE_MARKER" not in str(error)


@contextmanager
def _screen_server(tls=None):
    state = {"mode": "clean", "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append(request)
            mode = state["mode"]
            text = request["messages"][0]["content"]
            if mode == "slow":
                time.sleep(0.3)
            if mode == "transformed":
                text = "a transformed message"
            response = json.dumps(payload(text)).encode()
            if mode == "large":
                response = b"x" * 512
            if mode == "invalid":
                response = b"USER_PRIVATE_MARKER"
            if mode == "encoded":
                response = gzip.compress(b"x" * 100000)
            self.send_response(503 if mode == "status" else 200)
            self.send_header("Content-Type", "application/json")
            if mode == "encoded":
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            try:
                self.wfile.write(response)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    scheme = "https" if tls is not None else "http"
    try:
        yield f"{scheme}://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


@pytest.fixture
def local_screen():
    with _screen_server() as endpoint:
        yield endpoint


@pytest.fixture
def screen_pki(tmp_path, monkeypatch):
    # The fixture CA signs a screen certificate for the loopback IP and screen.test.
    monkeypatch.setitem(WORKLOADS, "guardrails", ("screen.test",))
    pki = tmp_path / "pki"
    generate(pki)
    return pki


def test_strict_screen_requires_https_mutual_tls_and_hostname(monkeypatch, screen_pki):
    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
    for url in ("http://localhost:8000", "https://localhost:8000"):
        with pytest.raises(TLSConfigurationError, match="mTLS"):
            GuardrailsHttpClient(GuardrailsConfig(enabled=True, url=url, mode="shadow"))
    prefix = "COUNCIL_GUARDRAILS_TLS_"
    monkeypatch.setenv(prefix + "ENABLED", "true")
    monkeypatch.setenv(prefix + "CA_FILE", str(screen_pki / "ca.crt"))
    with pytest.raises(TLSConfigurationError, match="mTLS"):
        GuardrailsHttpClient(GuardrailsConfig(enabled=True, url="https://localhost:8000"))
    monkeypatch.setenv(prefix + "CERT_FILE", str(screen_pki / "council.crt"))
    monkeypatch.setenv(prefix + "KEY_FILE", str(screen_pki / "council.key"))
    monkeypatch.setenv(prefix + "VERIFY_HOSTNAME", "false")
    with pytest.raises(TLSConfigurationError, match="mTLS"):
        GuardrailsHttpClient(GuardrailsConfig(enabled=True, url="https://localhost:8000"))


@pytest.mark.asyncio
async def test_strict_screen_presents_identity_and_checks_hostname(monkeypatch, screen_pki):
    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
    prefix = "COUNCIL_GUARDRAILS_TLS_"
    monkeypatch.setenv(prefix + "ENABLED", "true")
    monkeypatch.setenv(prefix + "CA_FILE", str(screen_pki / "ca.crt"))
    monkeypatch.setenv(prefix + "CERT_FILE", str(screen_pki / "council.crt"))
    monkeypatch.setenv(prefix + "KEY_FILE", str(screen_pki / "council.key"))
    tls = ServerTLSConfig(
        enabled=True,
        cert_file=str(screen_pki / "guardrails.crt"),
        key_file=str(screen_pki / "guardrails.key"),
        client_ca_file=str(screen_pki / "ca.crt"),
        require_client_cert=True,
    ).ssl_context()
    assert tls is not None
    with _screen_server(tls) as (url, state):
        client = GuardrailsHttpClient(GuardrailsConfig(enabled=True, url=url))
        assert (await client.evaluate("routine request")).allow
        assert len(state["requests"]) == 1
        # The same loopback listener has no localhost DNS SAN.
        wrong_name = GuardrailsHttpClient(
            GuardrailsConfig(enabled=True, url=url.replace("127.0.0.1", "localhost"))
        )
        with pytest.raises(GuardrailsEvaluationError) as error:
            await wrong_name.evaluate("routine request")
        assert error.value.reason_code == "unavailable"
        assert "certificate verify failed" in str(error.value.__cause__).lower()
        assert len(state["requests"]) == 1


@pytest.mark.asyncio
async def test_real_socket_wire_contract_and_snapshot(local_screen, monkeypatch):
    url, state = local_screen
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    config = GuardrailsConfig(enabled=True, url=url, config_id="profile-a")
    client = GuardrailsHttpClient(config)
    config.config_id = "changed-after-client-creation"
    decision = await client.evaluate("safe prose")
    assert decision.status == "clean" and decision.allow
    sent = state["requests"][0]
    assert sent["guardrails"]["config_id"] == "profile-a"
    assert sent["guardrails"]["options"]["rails"] == ["input"]
    assert sent["guardrails"]["options"]["log"]["activated_rails"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,code",
    [
        ("status", "unavailable"),
        ("encoded", "invalid_response"),
        ("invalid", "invalid_response"),
        ("transformed", "transformed_response"),
        ("large", "response_too_large"),
    ],
)
async def test_http_failures_are_bounded(local_screen, mode, code):
    url, state = local_screen
    state["mode"] = mode
    client = GuardrailsHttpClient(GuardrailsConfig(enabled=True, url=url, max_response_bytes=400))
    with pytest.raises(GuardrailsEvaluationError) as error:
        await client.evaluate("safe prose")
    assert error.value.reason_code == code
    assert "USER_PRIVATE_MARKER" not in str(error.value)


@pytest.mark.asyncio
async def test_oversized_utf8_never_calls_server(local_screen):
    url, state = local_screen
    client = GuardrailsHttpClient(GuardrailsConfig(enabled=True, url=url, max_input_bytes=4))
    with pytest.raises(GuardrailsEvaluationError) as error:
        await client.evaluate("☃☃")
    assert error.value.reason_code == "input_too_large"
    assert not state["requests"]


@pytest.mark.asyncio
async def test_deadline_releases_slot(local_screen):
    url, state = local_screen
    client = GuardrailsHttpClient(
        GuardrailsConfig(enabled=True, url=url, timeout_ms=100, max_in_flight=1)
    )
    state["mode"] = "slow"
    with pytest.raises(GuardrailsEvaluationError) as error:
        await client.evaluate("safe prose")
    assert error.value.reason_code == "timeout"
    state["mode"] = "clean"
    assert (await client.evaluate("safe prose")).allow


@pytest.mark.asyncio
async def test_external_cancellation_releases_slot(local_screen):
    url, state = local_screen
    state["mode"] = "slow"
    client = GuardrailsHttpClient(GuardrailsConfig(enabled=True, url=url, max_in_flight=1))
    task = asyncio.create_task(client.evaluate("safe prose"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state["mode"] = "clean"
    assert (await client.evaluate("safe prose")).allow


@pytest.mark.parametrize(
    "outcome,code",
    [
        ({"decision": "allow", "failed": True}, "invalid_response"),
        ({"decision": "transform", "transforms": []}, "transformed_response"),
        ({"decision": "allow", "transforms": [{"type": "redact"}]}, "transformed_response"),
        ({"decision": "unknown"}, "invalid_response"),
        ({"decision": []}, "invalid_response"),
        ({"failed": "false"}, "invalid_response"),
    ],
)
def test_explicit_action_failure_or_transformation_is_not_clean(outcome, code):
    data = payload()
    data["guardrails"]["log"]["activated_rails"][0]["executed_actions"][0]["return_value"] = outcome
    with pytest.raises(GuardrailsEvaluationError) as error:
        parse_screen_response(data, expected_text="safe prose")
    assert error.value.reason_code == code


def test_reported_action_block_is_not_clean():
    data = payload()
    data["guardrails"]["log"]["activated_rails"][0]["executed_actions"][0]["return_value"] = {
        "decision": "block",
        "failed": False,
        "transforms": [],
    }
    result = parse_screen_response(data, expected_text="safe prose")
    assert result.status == "blocked" and result.blocked and not result.allow
