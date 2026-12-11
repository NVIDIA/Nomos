# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock

import pytest

from nemo_relay_nomos.nomos_client import McpCouncil
from nemo_relay_nomos.settings import Connection


@pytest.mark.asyncio
async def test_agent_bearer_uses_the_existing_token_and_omits_it_from_arguments():
    client = McpCouncil(
        Connection(
            agent_id="worker",
            council_id="council-prod",
            auth_token="fixture-credential",
            auth_token_in_header=True,
        )
    )
    client._call = AsyncMock(return_value={"status": "approved"})
    result = await client.authorize(agent_id="worker", auth_token="fixture-credential")
    assert client._headers()["Authorization"] == "Bearer fixture-credential"
    client._call.assert_awaited_once_with("council_authorize", {"agent_id": "worker"})
    assert result["status"] == "approved"
