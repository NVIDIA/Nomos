# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Tests for WritFactory — Phase 3.1.

Tests minting, signing, serialization, and risk-level TTL mapping.
"""

import asyncio
import base64
import json
from unittest.mock import AsyncMock

import pytest

from nomos.auth.writ_factory import (
    WritFactory,
    WritIssuanceEvent,
    WritPersistenceError,
    WritSigningExpiredError,
    _compute_intent_hash,
)
from nomos.level_0.crypto.signing import KeyPair
from nomos.level_0.types import Intent, PackagedFile
from nomos.level_0.types.intent import CommandType
from nomos.level_0.types.writ import VoteSummary
from trusted_executor_contract import WritOfExecution


def _make_intent(command: str = "echo hello") -> Intent:
    return Intent.create(
        agent_id="agent-dev",
        action_type="system.info",
        description="Test command for writ factory",
        target_resource="/tmp",
        justification="Testing",
        command=command,
        parameters={"command": command},
    )


def _make_packaged_file() -> PackagedFile:
    return PackagedFile(
        path="scripts/task.sh",
        content_base64=base64.b64encode(b"#!/bin/sh\necho packaged\n").decode(),
        mode="0755",
        description="Test packaged shell script",
    )


def _make_factory(key_pair: KeyPair = None) -> tuple:
    """Returns (factory, key_pair)."""
    kp = key_pair or KeyPair.generate(key_id="council-test")
    factory = WritFactory(council_key_pair=kp, council_id="council-test")
    return factory, kp


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "storage", "link"),
    [
        (None, "acknowledged", "acknowledged"),
        ("signing", "not_attempted", "not_attempted"),
        ("store_writ", "uncertain", "not_attempted"),
        ("link_intent", "acknowledged", "uncertain"),
    ],
)
async def test_audit_distinguishes_writ_issuance_outcomes(failure, storage, link):
    intent = _make_intent()
    key = KeyPair.generate(key_id="council-test")
    store = AsyncMock()
    auditor = AsyncMock()
    if failure == "store_writ":
        store.store_writ.side_effect = TimeoutError("private provider error")
    elif failure == "link_intent":
        store.store_intent.side_effect = TimeoutError("private provider error")

    factory = WritFactory(
        council_key_pair=key,
        store=store,
        sign_async=AsyncMock(side_effect=OSError("private signer error"))
        if failure == "signing"
        else None,
        audit_issuance=auditor,
    )
    if failure in {"signing", "store_writ"}:
        with pytest.raises(OSError if failure == "signing" else WritPersistenceError):
            await factory.mint_writ(intent, "agent-dev", "quorum", [], "low")
        store.store_intent.assert_not_awaited()
        writ = None
    else:
        writ = await factory.mint_writ(intent, "agent-dev", "quorum", [], "low")

    started, outcome = (call.args[0] for call in auditor.await_args_list)
    assert started["outcome"] == "started"
    assert outcome["outcome"] == ("failed" if writ is None else "completed")
    assert started["writ_id"] == outcome["writ_id"]
    assert outcome["intent_id"] == intent.intent_id
    assert outcome["signature_confirmed"] is (failure != "signing")
    assert outcome["writ_storage"] == storage
    assert outcome["intent_link"] == link
    assert outcome["stage"] == (failure or "complete")
    assert "private" not in str(outcome)
    if writ is not None:
        assert outcome["writ_id"] == writ.writ_id


@pytest.mark.asyncio
async def test_mint_withholds_writ_when_approval_expires_during_completed_audit():
    approval_is_current = True

    async def record_issuance(event: WritIssuanceEvent) -> None:
        nonlocal approval_is_current
        if event["outcome"] == "completed":
            approval_is_current = False

    auditor = AsyncMock(side_effect=record_issuance)
    factory = WritFactory(
        council_key_pair=KeyPair.generate(key_id="council-test"),
        store=AsyncMock(),
        audit_issuance=auditor,
    )

    with pytest.raises(WritSigningExpiredError, match="approval expired during writ mint"):
        await factory.mint_writ(
            _make_intent(),
            "agent-dev",
            "quorum",
            [],
            "low",
            still_approved=lambda: approval_is_current,
        )

    started, completed = (call.args[0] for call in auditor.await_args_list)
    assert started["outcome"] == "started"
    assert completed["outcome"] == "completed"
    assert completed["signature_confirmed"] is True
    assert completed["writ_storage"] == "acknowledged"
    assert completed["intent_link"] == "acknowledged"


@pytest.mark.asyncio
async def test_cancelled_write_leaves_mint_outcome_unresolved():
    auditor = AsyncMock()
    store = AsyncMock()
    store.store_writ.side_effect = asyncio.CancelledError
    factory = WritFactory(
        council_key_pair=KeyPair.generate(key_id="council-test"),
        store=store,
        audit_issuance=auditor,
    )

    with pytest.raises(asyncio.CancelledError):
        await factory.mint_writ(_make_intent(), "agent-dev", "quorum", [], "low")

    assert [call.args[0]["outcome"] for call in auditor.await_args_list] == ["started"]
    store.store_intent.assert_not_awaited()


@pytest.mark.asyncio
async def test_ordinary_mint_still_succeeds_if_audit_is_unavailable():
    auditor = AsyncMock(side_effect=TimeoutError)
    factory = WritFactory(
        council_key_pair=KeyPair.generate(key_id="council-test"),
        audit_issuance=auditor,
    )

    writ = await factory.mint_writ(_make_intent(), "agent-dev", "quorum", [], "low")

    assert writ.signature
    assert auditor.await_count == 2
    assert auditor.await_args.args[0]["writ_storage"] == "not_attempted"


class TestMintWrit:
    @pytest.mark.asyncio
    async def test_shell_destination_is_covered_by_signature_and_intent_hash(self):
        factory, kp = _make_factory()
        intent = _make_intent().model_copy(update={"target_host": "staging.node-1"})
        other = intent.model_copy(update={"target_host": "staging.node-2"})
        writ = await factory.mint_writ(intent, "agent-dev", "quorum", [], "low")
        raw = json.loads(base64.b64decode(factory.serialize_writ(writ)))

        assert raw["target_host"] == "staging.node-1"
        assert raw["writ_version"] == 3
        assert writ.intent_hash != _compute_intent_hash(other)
        executor_writ = WritOfExecution.model_validate(raw)
        assert not executor_writ.verify(kp.public_key)
        assert executor_writ.verify(kp.public_key, supports_destination_binding=True)
        assert not WritOfExecution.model_validate({**raw, "target_host": other.target_host}).verify(
            kp.public_key, supports_destination_binding=True
        )
        raw.pop("target_host")
        raw.pop("writ_version")
        assert not WritOfExecution.model_validate(raw).verify(kp.public_key)

    @pytest.mark.asyncio
    async def test_factory_rejects_invalid_shell_destination(self):
        factory, _ = _make_factory()
        intent = _make_intent().model_copy(update={"target_host": "https://node-1"})
        with pytest.raises(ValueError, match="canonical shell destination ID"):
            await factory.mint_writ(intent, "agent-dev", "quorum", [], "low")

    @pytest.mark.asyncio
    async def test_writ_is_withheld_when_configured_storage_fails(self):
        store = AsyncMock()
        store.store_writ.side_effect = OSError("internal storage detail")
        key = KeyPair.generate(key_id="council-test")
        factory = WritFactory(council_key_pair=key, council_id="council-test", store=store)

        with pytest.raises(WritPersistenceError, match="No writ issued") as exc:
            await factory.mint_writ(
                intent=_make_intent(),
                target_agent_id="agent-dev",
                threshold_used="quorum",
                member_votes=[],
                chairman_risk_level="low",
            )

        assert "internal storage detail" not in str(exc.value)
        store.store_writ.assert_awaited_once()
        store.store_intent.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_writ_survives_secondary_index_failure_after_persistence(self):
        store = AsyncMock()
        store.store_intent.side_effect = OSError("intent index unavailable")
        key = KeyPair.generate(key_id="council-test")
        factory = WritFactory(council_key_pair=key, council_id="council-test", store=store)
        writ = await factory.mint_writ(
            intent=_make_intent(),
            target_agent_id="agent-dev",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )

        store.store_writ.assert_awaited_once_with(writ.writ_id, writ.model_dump(mode="json"))
        assert writ.verify(key.public_key)

    @pytest.mark.asyncio
    async def test_minted_writ_verifies(self):
        """Minted writ signature verifies against council public key."""
        factory, kp = _make_factory()
        intent = _make_intent()

        writ = await factory.mint_writ(
            intent=intent,
            target_agent_id="agent-dev",
            threshold_used="quorum",
            member_votes=[VoteSummary(member_id="m1", decision="approve")],
            chairman_risk_level="low",
        )

        assert writ.signature != ""
        assert writ.verify(kp.public_key) is True

    @pytest.mark.asyncio
    async def test_writ_has_correct_command(self):
        factory, _kp = _make_factory()
        intent = _make_intent("ls -la /tmp")

        writ = await factory.mint_writ(
            intent=intent,
            target_agent_id="agent-dev",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )

        assert writ.command == "ls -la /tmp"

    @pytest.mark.parametrize(
        ("command_type", "command", "error"),
        [
            (CommandType.SQL, "SELECT `name` FROM users", "backticks"),
            (CommandType.PYTHON, "def value():\n    return 1", "single line"),
        ],
    )
    @pytest.mark.asyncio
    async def test_refuses_unsupported_shell_writ_before_signing(
        self, command_type, command, error
    ):
        intent = Intent.create(
            agent_id="agent-dev",
            description="Review a typed command",
            target_resource="workspace",
            command_type=command_type,
            command=command,
        )
        sign = AsyncMock(side_effect=AssertionError("Unsupported shell Writ reached signing"))
        factory = WritFactory(council_key_pair=KeyPair.generate(), sign_async=sign)

        with pytest.raises(ValueError, match=error):
            await factory.mint_writ(intent, "agent-dev", "quorum", [], "low")

        sign.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_writ_id_unique(self):
        factory, _ = _make_factory()
        intent = _make_intent()

        writ1 = await factory.mint_writ(
            intent=intent,
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )
        writ2 = await factory.mint_writ(
            intent=intent,
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )

        assert writ1.writ_id != writ2.writ_id

    @pytest.mark.asyncio
    async def test_nonce_unique(self):
        factory, _ = _make_factory()
        intent = _make_intent()

        writ1 = await factory.mint_writ(
            intent=intent,
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )
        writ2 = await factory.mint_writ(
            intent=intent,
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )

        assert writ1.nonce != writ2.nonce

    @pytest.mark.asyncio
    async def test_intent_hash_matches(self):
        """Intent hash in writ matches independent computation."""
        factory, _ = _make_factory()
        intent = _make_intent()

        writ = await factory.mint_writ(
            intent=intent,
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )

        expected_hash = _compute_intent_hash(intent)
        assert writ.intent_hash == expected_hash

    @pytest.mark.asyncio
    async def test_writ_carries_packaged_file(self):
        factory, kp = _make_factory()
        intent = _make_intent("/bin/sh scripts/task.sh")
        intent.packaged_files.append(_make_packaged_file())

        writ = await factory.mint_writ(
            intent=intent,
            target_agent_id="agent-dev",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )

        assert len(writ.packaged_files) == 1
        assert writ.packaged_files[0].sha256 == intent.packaged_files[0].sha256
        assert writ.verify(kp.public_key) is True


class TestRiskLevelTTL:
    @pytest.mark.asyncio
    async def test_low_risk_300s(self):
        factory, _ = _make_factory()
        writ = await factory.mint_writ(
            intent=_make_intent(),
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )
        ttl = writ.expires_at - writ.issued_at
        assert abs(ttl - 300) < 1

    @pytest.mark.asyncio
    async def test_medium_risk_120s(self):
        factory, _ = _make_factory()
        writ = await factory.mint_writ(
            intent=_make_intent(),
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="medium",
        )
        ttl = writ.expires_at - writ.issued_at
        assert abs(ttl - 120) < 1

    @pytest.mark.asyncio
    async def test_high_risk_60s(self):
        factory, _ = _make_factory()
        writ = await factory.mint_writ(
            intent=_make_intent(),
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="high",
        )
        ttl = writ.expires_at - writ.issued_at
        assert abs(ttl - 60) < 1

    @pytest.mark.asyncio
    async def test_critical_risk_30s(self):
        factory, _ = _make_factory()
        writ = await factory.mint_writ(
            intent=_make_intent(),
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="critical",
        )
        ttl = writ.expires_at - writ.issued_at
        assert abs(ttl - 30) < 1


class TestSerialization:
    @pytest.mark.asyncio
    async def test_serialize_deserialize_roundtrip(self):
        """serialize → deserialize → verify"""
        factory, kp = _make_factory()
        writ = await factory.mint_writ(
            intent=_make_intent(),
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[VoteSummary(member_id="m1", decision="approve")],
            chairman_risk_level="low",
        )

        blob = WritFactory.serialize_writ(writ)
        raw = json.loads(base64.b64decode(blob))
        assert "writ_version" not in raw
        assert "target_host" not in raw
        restored = WritFactory.deserialize_writ(blob)

        assert restored.writ_id == writ.writ_id
        assert restored.command == writ.command
        assert restored.nonce == writ.nonce
        assert restored.packaged_files == writ.packaged_files
        assert restored.signature == writ.signature
        assert restored.verify(kp.public_key) is True

    @pytest.mark.asyncio
    async def test_member_votes_stripped_from_blob(self):
        """member_votes must not appear in the serialized blob (not signed)."""
        import base64
        import json

        factory, kp = _make_factory()
        writ = await factory.mint_writ(
            intent=_make_intent(),
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[
                VoteSummary(member_id="m1", decision="approve"),
                VoteSummary(member_id="m2", decision="deny", risk_concerns=["dangerous"]),
            ],
            chairman_risk_level="low",
        )
        # Votes exist on the writ object
        assert len(writ.member_votes) == 2

        blob = WritFactory.serialize_writ(writ)
        decoded = json.loads(base64.b64decode(blob))

        # But NOT in the serialized blob
        assert "member_votes" not in decoded

        # Deserialized writ still verifies (votes default to empty list)
        restored = WritFactory.deserialize_writ(blob)
        assert restored.member_votes == []
        assert restored.verify(kp.public_key) is True

    @pytest.mark.asyncio
    async def test_serialized_blob_is_base64(self):
        import base64

        factory, _ = _make_factory()
        writ = await factory.mint_writ(
            intent=_make_intent(),
            target_agent_id="a",
            threshold_used="quorum",
            member_votes=[],
            chairman_risk_level="low",
        )

        blob = WritFactory.serialize_writ(writ)
        # Should be valid base64
        decoded = base64.b64decode(blob)
        assert len(decoded) > 0


class TestIntentHash:
    def test_deterministic(self):
        intent = _make_intent()
        h1 = _compute_intent_hash(intent)
        h2 = _compute_intent_hash(intent)
        assert h1 == h2

    def test_different_commands_different_hash(self):
        i1 = _make_intent("echo 1")
        i2 = _make_intent("echo 2")
        assert _compute_intent_hash(i1) != _compute_intent_hash(i2)
