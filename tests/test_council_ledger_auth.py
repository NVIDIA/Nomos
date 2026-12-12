# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Audit readers need a valid account, Council membership and an explicit grant."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.permissions import PermissionScope, permissions_for_role
from nomos.service.council_service import CouncilService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permissions", "councils", "allowed"),
    [
        (None, set(), False),
        ({"tool:write"}, {"test-council"}, False),
        ({"ledger:read"}, {"other-council"}, False),
        ({"ledger:read"}, {"test-council"}, True),
    ],
)
async def test_ledger_access_is_independent_of_optional_agent_auth(permissions, councils, allowed):
    service = CouncilService.__new__(CouncilService)
    service._settings = SimpleNamespace(council_id="test-council", require_auth=False)
    identity = AgentIdentity("reader", "", permissions, councils) if permissions else None
    service._authenticate = AsyncMock(return_value=identity)

    assert (await service.ledger_read_error("test-credential") is None) is allowed


def test_ledger_read_requires_an_explicit_grant():
    assert PermissionScope.LEDGER_READ == "ledger:read"
    admin = permissions_for_role("admin")
    assert PermissionScope.LEDGER_READ not in admin
    assert PermissionScope.RUNTIME_CONTEXT_ATTEST not in admin
