# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Optional live smoke tests for a deployed council gRPC proxy.

Set NOMOS_GRPC_SMOKE_ADDR, for example `127.0.0.1:9904`, to enable.
Remote targets use verified TLS. For mTLS or a private CA, configure
COUNCIL_GRPC_CLIENT_TLS_ENABLED and its CA, certificate, and key files.
"""

import json
import os
from ipaddress import ip_address
from urllib.parse import urlsplit

import grpc
import pytest

from nomos.grpc.v1 import council_pb2, council_pb2_grpc
from nomos_runtime import ClientTLSConfig

SMOKE_ADDR = os.environ.get("NOMOS_GRPC_SMOKE_ADDR", "")

pytestmark = pytest.mark.skipif(
    not SMOKE_ADDR,
    reason="set NOMOS_GRPC_SMOKE_ADDR to run live gRPC smoke tests",
)


def _smoke_channel(address):
    tls = ClientTLSConfig.from_env("COUNCIL_GRPC_CLIENT")
    if tls.enabled:
        return grpc.secure_channel(
            address, tls.grpc_channel_credentials(), tls.grpc_channel_options()
        )
    target = urlsplit(f"//{address}")
    host = target.hostname
    try:
        loopback = ip_address(host or "").is_loopback
    except ValueError:
        loopback = host == "localhost"
    if (
        loopback
        and target.port
        and not (target.path or target.username or target.query or target.fragment)
    ):
        return grpc.insecure_channel(address)
    return grpc.secure_channel(address, grpc.ssl_channel_credentials())


@pytest.fixture
def live_stub():
    channel = _smoke_channel(SMOKE_ADDR)
    try:
        grpc.channel_ready_future(channel).result(timeout=5)
        yield council_pb2_grpc.CouncilProxyStub(channel)
    finally:
        channel.close()


@pytest.fixture
def agent_metadata():
    token = os.environ.get("NOMOS_AUTH_TOKEN")
    if not token:
        pytest.skip("set NOMOS_AUTH_TOKEN to run authenticated gRPC tool calls")
    return (("authorization", f"Bearer {token}"),)


def test_live_grpc_health(live_stub):
    result = live_stub.Health(council_pb2.HealthRequest(), timeout=10)

    assert result.ok is True
    assert result.mcp_url
    assert result.error == ""


def test_live_grpc_get_public_key(live_stub, agent_metadata):
    result = live_stub.GetPublicKey(
        council_pb2.CouncilToolRequest(), timeout=10, metadata=agent_metadata
    )
    payload = json.loads(result.raw_json)

    assert result.tool_name == "council_get_public_key"
    assert len(payload["public_key_hex"]) == 64
    assert len(payload["fingerprint"]) == 64


def test_live_grpc_generic_call_tool_get_public_key(live_stub, agent_metadata):
    result = live_stub.CallTool(
        council_pb2.CallToolRequest(tool_name="council_get_public_key"),
        timeout=10,
        metadata=agent_metadata,
    )

    assert result.tool_name == "council_get_public_key"
    assert "public_key_hex" in json.loads(result.raw_json)
