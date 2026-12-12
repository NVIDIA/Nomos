# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A test account for native MCP tests that run without an account store."""

from types import SimpleNamespace

from nomos.auth.authenticator import AgentIdentity

MCP_ACCOUNT_TOKEN = "fixture-mcp-account"
MCP_ACCOUNT_HEADERS = {"Authorization": f"Bearer {MCP_ACCOUNT_TOKEN}"}


async def init_test_account(service, *, expected_token: str = MCP_ACCOUNT_TOKEN):
    """Supply a fixture account while exercising the real HTTP authentication path."""

    async def authenticate(token):
        if token != expected_token:
            return None
        return AgentIdentity("fixture-mcp-account", "", {"tool:write"}, set())

    service._authenticator = SimpleNamespace(authenticate=authenticate)
