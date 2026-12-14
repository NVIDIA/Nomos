# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
from pathlib import Path

import pytest

VALIDATOR = (
    Path(__file__).resolve().parents[1]
    / "deploy/kubernetes/nomos/files/gateway/19-validate-mcp-token.sh"
)


@pytest.mark.parametrize(
    ("value", "expected_status"),
    [
        ("Ab98_cD-0", 0),
        ("a", 0),  # The validator checks substitution safety. Operators generate strong tokens.
        ("-", 0),
        ("a" * 2048, 0),
        (None, 1),
        ("", 1),
        ("extra spaces", 1),
        ("line\nbreak", 1),
        ("value\n", 1),
        ('quoted"value', 1),
        ("unicode-é", 1),
    ],
)
def test_gateway_token_validation(value: str | None, expected_status: int) -> None:
    env = {} if value is None else {"MCP_PROXY_TOKEN": value}
    result = subprocess.run([str(VALIDATOR)], env=env, capture_output=True, text=True, check=False)

    assert result.returncode == expected_status
    assert result.stdout == ""
    if expected_status:
        assert "MONITOR_MCP_PROXY_TOKEN" in result.stderr
        assert "openssl rand -hex 32" in result.stderr
        if value:
            assert value not in result.stderr
    else:
        assert result.stderr == ""
