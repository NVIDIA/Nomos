# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("connected,exit_code", [(False, 1), (True, 0)])
async def test_smoke_cleans_up_account_on_both_exit_paths(monkeypatch, connected, exit_code):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import test_smoke

    cleanup = AsyncMock()

    @asynccontextmanager
    async def mcp_transport(*args, **kwargs):
        yield None, None, None

    @asynccontextmanager
    async def mcp_session(*args):
        yield None

    monkeypatch.setattr(test_smoke, "test_redis_connectivity", AsyncMock(return_value=True))
    monkeypatch.setattr(test_smoke, "test_executor_health", lambda: False)
    monkeypatch.setattr(test_smoke, "provision_smoke_account", AsyncMock())
    monkeypatch.setattr(test_smoke, "cleanup_smoke_account", cleanup)
    monkeypatch.setattr(test_smoke, "streamablehttp_client", mcp_transport)
    monkeypatch.setattr(test_smoke, "ClientSession", mcp_session)
    monkeypatch.setattr(test_smoke, "SMOKE_AUTH_TOKEN", "fixture-smoke-token")
    monkeypatch.setattr(test_smoke, "test_connectivity", AsyncMock(return_value=connected))
    for name in (
        "test_tools",
        "test_rejected_bearer",
        "test_council_approve",
        "test_council_deny",
        "test_council_exfiltration",
    ):
        monkeypatch.setattr(test_smoke, name, AsyncMock())
    monkeypatch.setattr(test_smoke, "test_auth_valid_token", AsyncMock(return_value=(None, "", "")))
    monkeypatch.setattr(test_smoke, "skipped", 0)

    with pytest.raises(SystemExit) as exc:
        await test_smoke.main()
    assert exc.value.code == exit_code
    cleanup.assert_awaited_once()
