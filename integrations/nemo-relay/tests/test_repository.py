# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Own native transaction tests sharing the existing EvidenceStore connection."""

from dataclasses import replace

import pytest

from nemo_relay_nomos.repository import EvidenceStore, StoreError
from nemo_relay_nomos.settings import Limits


def entry(key="call-a", *, scope="session-a", state="CAPTURED", expires=1100, value=None):
    return {
        "kind": "call",
        "key": key,
        "scope": scope,
        "state": state,
        "value": {"marker": key} if value is None else value,
        "created": 1000.0,
        "expires": float(expires),
        "critical": True,
    }


@pytest.fixture
def store():
    store = EvidenceStore(("agent", "council", "broker"), Limits())
    yield store
    store.close()


def test_native_rows_use_existing_single_connection_and_detached_bytes(store):
    connection = store.db
    record = entry(value={"nested": ["original"]})
    store.native_commit([record], [("call", "call-a", None)], now=1000)
    record["value"]["nested"].clear()
    held = store.native_get("call", "call-a", now=1001)
    assert held["value"] == {"nested": ["original"]}
    held["value"].clear()
    assert store.native_get("call", "call-a", now=1001)["value"] == {"nested": ["original"]}
    assert store.db is connection
    assert connection.execute("PRAGMA database_list").fetchone()[2] == ""


def test_atomic_compare_swap_rolls_back_every_write(store):
    store.native_commit([entry()], [("call", "call-a", None)], now=1000)
    with pytest.raises(StoreError, match="native_state_conflict"):
        store.native_commit(
            [entry("call-b"), entry(state="CLAIMED")],
            [("call", "call-b", None), ("call", "call-a", "wrong-digest")],
            now=1001,
        )
    assert store.native_get("call", "call-b", now=1001) is None
    assert store.native_get("call", "call-a", now=1001)["state"] == "CAPTURED"


def test_nonce_and_call_transition_commit_together_once(store):
    store.native_commit([entry()], [("call", "call-a", None)], now=1000)
    old = store.native_get("call", "call-a", now=1001)
    store.native_commit(
        [entry(state="CLAIMED")], [("call", "call-a", old["digest"])], now=1001, nonce=("writ-a", "01" * 32)
    )
    assert store.native_get("call", "call-a", now=1001)["state"] == "CLAIMED"
    with pytest.raises(StoreError, match="writ_replayed"):
        store.native_commit(
            [entry("call-b")], [("call", "call-b", None)], now=1001, nonce=("writ-a", "01" * 32)
        )
    assert store.native_get("call", "call-b", now=1001) is None


def test_retention_removes_private_content_but_preserves_replay_fences(store):
    store.native_commit(
        [entry(expires=1002)], [("call", "call-a", None)], now=1000, nonce=("writ-a", "01" * 32)
    )
    expired = store.native_get("call", "call-a", now=1003)
    assert expired["value"] is None and expired["expired"] is True
    assert store.native_scan("call", "session-a", now=1003) == []
    with pytest.raises(StoreError, match="native_state_conflict"):
        store.native_commit([entry()], [("call", "call-a", None)], now=1003)
    assert not store.claim_writ("writ-a", "01" * 32)


def test_quota_refusal_rolls_back_and_does_not_consume_nonce():
    store = EvidenceStore(("agent", "council", "broker"), replace(Limits(), max_storage_bytes=4096))
    try:
        with pytest.raises(StoreError, match="storage_quota_exceeded"):
            store.native_commit(
                [entry(value={"oversize": "x" * 5000})],
                [("call", "call-a", None)],
                now=1000,
                nonce=("writ-a", "01" * 32),
            )
        assert store.native_get("call", "call-a", now=1001) is None
        assert store.claim_writ("writ-a", "01" * 32)
    finally:
        store.close()


def test_integrity_failure_does_not_return_changed_content(store):
    store.native_commit([entry()], [("call", "call-a", None)], now=1000)
    store.db.execute("UPDATE native_state SET payload=?", (b'{"modified":true}',))
    with pytest.raises(StoreError, match="native_integrity_failure"):
        store.native_get("call", "call-a", now=1001)


def test_native_quota_reserves_all_broker_frame_buffers():
    store = EvidenceStore(("agent", "council", "broker"), replace(Limits(), max_storage_bytes=16 * 1048576))
    try:
        with pytest.raises(StoreError, match="storage_quota_exceeded"):
            store.native_commit([entry()], [("call", "call-a", None)], now=1000)
        assert store.native_get("call", "call-a", now=1001) is None
    finally:
        store.close()


def test_expired_claim_releases_completion_budget_but_keeps_its_lifetime_identity():
    limits = Limits(conversation_share_percent=100)
    # One pending call fits above the broker's fixed frame allowance, two don't.
    limits = replace(limits, max_storage_bytes=16 * 1048576 + limits.reserve_bytes + 32768)
    store = EvidenceStore(("agent", "council", "broker"), limits)
    first = entry("first", state="CLAIMED", expires=1002)
    second = entry("second", state="CLAIMED")
    try:
        store.native_commit([first], [("call", "first", None)], now=1000)
        with pytest.raises(StoreError, match="storage_quota_exceeded"):
            store.native_commit([second], [("call", "second", None)], now=1001)
        store.native_commit([second], [("call", "second", None)], now=1003)
        tombstone = store.native_get("call", "first", now=1003)
        assert tombstone["critical"] and tombstone["expired"] and tombstone["value"] is None
        with pytest.raises(StoreError, match="native_state_conflict"):
            store.native_commit([first], [("call", "first", None)], now=1003)
    finally:
        store.close()


@pytest.mark.parametrize(
    ("share", "next_scope"), [(100, "session-b"), (1, "session-a")], ids=["global", "scope"]
)
def test_recorded_unknown_releases_first_observation_budget_without_releasing_call(share, next_scope):
    limits = Limits(conversation_share_percent=share)
    one_pending = limits.reserve_bytes + 32768
    # Exercise both the global cap above the frame allowance and a single scope's share.
    storage = 16 * 1048576 + one_pending if share == 100 else 100 * one_pending
    store = EvidenceStore(("agent", "council", "broker"), replace(limits, max_storage_bytes=storage))
    first = entry("first", state="OUTCOME_UNKNOWN")
    second = entry("second", scope=next_scope, state="CLAIMED")
    try:
        store.native_commit([first], [("call", "first", None)], now=1000)
        with pytest.raises(StoreError, match="storage_quota_exceeded"):
            store.native_commit([second], [("call", "second", None)], now=1001)
        held = store.native_get("call", "first", now=1001)
        recorded = {**first, "value": {"observation": {"outcome": "cancelled"}}}
        store.native_commit([recorded], [("call", "first", held["digest"])], now=1001)
        store.native_commit([second], [("call", "second", None)], now=1001)
        held = store.native_get("call", "first", now=1001)
        assert held["state"] == "OUTCOME_UNKNOWN" and held["value"] == recorded["value"]
        with pytest.raises(StoreError, match="native_state_conflict"):
            store.native_commit([first], [("call", "first", None)], now=1001)
    finally:
        store.close()


def test_expired_bindings_release_active_budget_but_retain_accounted_reuse_history(store, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("nemo_relay_nomos.repository.time.time", lambda: clock[0])
    store.limits = replace(
        store.limits, max_invocations=1, max_storage_bytes=1280, conversation_share_percent=100
    )
    origin = store.open_native_turn("agent", "request")
    store.bind_native_calls(origin, [("first", "read_file")])
    clock[0] += store.limits.retention_seconds + 1
    origin = store.open_native_turn("agent", "second request")
    store.bind_native_calls(origin, [("second", "read_file")])
    clock[0] += store.limits.retention_seconds + 1
    origin = store.open_native_turn("agent", "third request")
    with pytest.raises(StoreError, match="storage_quota_exceeded"):
        store.bind_native_calls(origin, [("third", "read_file")])
    with pytest.raises(StoreError, match="native_call_id_reused"):
        store.bind_native_calls(origin, [("first", "read_file")])


def test_host_approval_scope_survives_expiry_of_an_unrelated_native_turn(store, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("nemo_relay_nomos.repository.time.time", lambda: now[0])
    store.open_native_turn("agent-a", "first request")
    now[0] += 1
    scope = store.host_approval_scope("example.application", "subject")
    now[0] += store.limits.retention_seconds - 0.5
    store.open_native_turn("agent-b", "independent request")
    assert store.db.execute("SELECT id FROM conversations WHERE id=?", (scope,)).fetchone()["id"] == scope
    assert store.db.execute("SELECT id FROM conversations WHERE id=?", ("agent-a",)).fetchone() is None
