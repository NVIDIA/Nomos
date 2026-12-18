# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shell Writ destination checks at both executor dispatch boundaries."""

import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from executors.docker.config import ExecutorConfig
from executors.docker.enforcer import WritEnforcer
from executors.openshell.client import OpenShellResult
from executors.openshell.config import OpenShellExecutorConfig
from executors.openshell.enforcer import OpenShellEnforcer
from nomos.auth.writ_factory import WritFactory
from nomos.level_0.crypto.signing import KeyPair
from nomos.level_0.types.writ import WritOfExecution
from nomos.service.schemas import AuthorizeInput
from trusted_executor_contract import ExecutionContext, validate_agent_binding
from trusted_executor_contract import WritOfExecution as ExecutorWrit


@pytest.mark.parametrize(
    ("binding", "expected"),
    [
        pytest.param(
            {},
            b'{"chairman_risk_level":"medium","command":"echo hello","council_id":"",'
            b'"expires_at":2.0,"intent_hash":"h","issued_at":1.0,"ledger_entry_hash":"",'
            b'"max_executions":1,"nonce":"n","packaged_files":[],"target_agent_id":"a",'
            b'"threshold_used":"unanimous","working_directory":"","writ_id":"w"}',
            id="legacy",
        ),
        pytest.param(
            {"target_host": "node-a", "writ_version": 3},
            b'{"chairman_risk_level":"medium","command":"echo hello","council_id":"",'
            b'"expires_at":2.0,"intent_hash":"h","issued_at":1.0,"ledger_entry_hash":"",'
            b'"max_executions":1,"nonce":"n","packaged_files":[],"target_agent_id":"a",'
            b'"target_host":"node-a","threshold_used":"unanimous","working_directory":"",'
            b'"writ_id":"w","writ_version":3}',
            id="v3",
        ),
    ],
)
def test_shell_writ_canonical_bytes(binding, expected):
    writ = WritOfExecution(
        writ_id="w",
        intent_hash="h",
        command="echo hello",
        target_agent_id="a",
        issued_at=1.0,
        expires_at=2.0,
        nonce="n",
        **binding,
    )
    assert writ.canonical_bytes() == expected
    assert ExecutorWrit.model_validate_json(writ.model_dump_json()).canonical_bytes() == expected


@pytest.mark.parametrize("host", ["NODE-A", "node-a\n", " node-a", "https://node-a", "-node-a"])
def test_authorization_rejects_noncanonical_destination(host):
    with pytest.raises(ValidationError, match="canonical shell destination ID"):
        AuthorizeInput(
            agent_id="agent", command="echo hello", working_directory="/tmp", target_host=host
        )


@pytest.mark.parametrize("config_type", [ExecutorConfig, OpenShellExecutorConfig])
def test_destination_policy_loads_from_executor_yaml(tmp_path, monkeypatch, config_type):
    path = tmp_path / "executor.yaml"
    path.write_text(
        "executor:\n  destination_id: node-a\n  require_target_host: true\n"
        "openshell:\n  endpoint: http://sandbox-a:8080\n"
    )
    monkeypatch.setenv("EXECUTOR_CONFIG", str(path))
    monkeypatch.delenv("OPENSHELL_ENDPOINT", raising=False)
    config = config_type.load()
    assert config.destination_id == "node-a"
    assert config.require_target_host is True


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["docker", "openshell"])
@pytest.mark.parametrize(
    ("version", "host", "local_id", "required", "expected_stage"),
    [
        (3, "node-a", "node-a", True, "passed"),
        (3, "node-a", "node-a", False, "passed"),
        (3, "node-b", "node-a", False, "destination"),
        (3, "node-a", "", False, "destination"),
        (3, "node-a", "NODE-A", True, "destination"),
        (3, "NODE-A", "node-a", False, "destination"),
        (3, None, "node-a", False, "destination"),
        (None, "node-a", "node-a", False, "destination"),
        (None, None, "node-a", True, "destination"),
        (None, None, "", False, "passed"),
    ],
)
async def test_shell_destination_gates_dispatch(
    backend, version, host, local_id, required, expected_stage, tmp_path, monkeypatch
):
    key = KeyPair.generate(key_id="test-council")
    nonce_store = SimpleNamespace(
        claim_nonce=AsyncMock(return_value=True), report_outcome=AsyncMock()
    )
    policy = {
        "allowed_working_directories": [str(tmp_path)],
        "destination_id": local_id,
        "require_target_host": required,
    }
    if backend == "docker":
        enforcer = WritEnforcer(key.public_key, nonce_store, ExecutorConfig(**policy))
        dispatch = Mock(return_value=SimpleNamespace(returncode=0, stdout="hello", stderr=""))
        monkeypatch.setattr("executors.docker.enforcer.subprocess.run", dispatch)
    else:
        config = OpenShellExecutorConfig(**policy, openshell_endpoint="http://127.0.0.1:8080")
        enforcer = OpenShellEnforcer(key.public_key, nonce_store, config)
        dispatch = AsyncMock(return_value=OpenShellResult(exit_code=0, stdout="hello"))
        monkeypatch.setattr(enforcer._openshell, "execute", dispatch)

    now = time.time()
    writ = WritOfExecution(
        writ_id="writ-test",
        intent_hash="intent-test",
        command="echo hello",
        working_directory=str(tmp_path),
        target_agent_id="agent",
        issued_at=now - 1,
        expires_at=now + 60,
        nonce="nonce",
        target_host=host,
        **({"writ_version": version} if version is not None else {}),
    )
    context = ExecutionContext(headers={"X-Target-Host": host or "node-a"})
    blob = WritFactory.serialize_writ(writ.sign(key.private_key))
    assert validate_agent_binding(blob, "agent") is None
    result = await enforcer.execute_writ(blob, context)

    assert result.verification_stage == expected_stage, result.error
    if expected_stage == "passed":
        assert result.success
        if isinstance(dispatch, AsyncMock):
            dispatch.assert_awaited_once()
        else:
            dispatch.assert_called_once()
        nonce_store.claim_nonce.assert_awaited_once()
    else:
        assert not result.success
        dispatch.assert_not_called()
        nonce_store.claim_nonce.assert_not_awaited()


@pytest.mark.parametrize("version", [None, "3", 3.0, 4])
@pytest.mark.asyncio
async def test_executor_contract_rejects_an_explicit_unsupported_version(version):
    raw = {
        "writ_id": "writ-test",
        "intent_hash": "intent-test",
        "command": "echo hello",
        "target_agent_id": "agent",
        "issued_at": 1.0,
        "expires_at": 2.0,
        "nonce": "nonce",
        "writ_version": version,
    }
    with pytest.raises(ValidationError, match="shell writ_version must be integer 3"):
        ExecutorWrit.model_validate(raw)
    blob = base64.b64encode(json.dumps(raw).encode()).decode()
    nonce_store = SimpleNamespace(claim_nonce=AsyncMock())
    enforcer = WritEnforcer(b"k" * 32, nonce_store, ExecutorConfig())

    binding_error = validate_agent_binding(blob, "agent")
    assert binding_error is not None
    assert binding_error.verification_stage == "destination"
    assert await enforcer.execute_writ(blob) == binding_error
    nonce_store.claim_nonce.assert_not_awaited()


def test_executor_contract_schema_allows_omitting_writ_version():
    schema = ExecutorWrit.model_json_schema()

    assert "writ_version" not in schema["required"]
    version = schema["properties"]["writ_version"]
    assert version["type"] == "integer"
    assert version["const"] == 3
