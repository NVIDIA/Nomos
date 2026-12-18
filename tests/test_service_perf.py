# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit and concurrency tests for Wave 1 performance upgrades (Perf #1, #5, #6)."""

from __future__ import annotations

import asyncio
import base64
import os
import queue
import shutil
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from executors.common import certify_execution_result, load_or_create_executor_identity
from nomos.config.settings import CouncilSettings, load_council_catalog
from nomos.level_0.types.workflow_snapshot import WorkflowSnapshot
from nomos.service import registry as registry_module
from nomos.service.council_service import CouncilService
from nomos.service.evidence import verify_certified_evidence_batch
from nomos.service.registry import CouncilRegistry, get_registry
from nomos.service.schemas import AuthorizeInput, AuthorizeOutput, ProposeIntentInput
from nomos.service.workflow_runtime import WorkflowRuntime
from trusted_executor_contract import ExecutionResult, WritOfExecution

# ── Shared Helpers ──────────────────────────────────────────────────────────


async def _wait_thread_event(event: threading.Event, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not event.is_set():
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("Timed out waiting for worker event")
        await asyncio.sleep(0.001)


def _minimal_council_dict(*, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "require_auth": False,
        "require_council_membership": True,
        "llm_backends": {},
        "members": [],
        "opa": {"enabled": False},
        "council_key_path": "",
        "ledger_path": "",
        "redis": {"host": ""},
        "storage": {"mode": "redis"},
        "telemetry": {"enabled": False, "redis_enabled": False},
    }
    if metadata is not None:
        data["metadata"] = metadata
    return data


def _write_catalog_with_profile(tmp_path: Path, *, tag: str = "init") -> tuple[Path, Path]:
    profile_dir = tmp_path / "councils"
    profile_dir.mkdir(exist_ok=True)
    profile_path = profile_dir / "council-a.yaml"
    profile = _minimal_council_dict(metadata={"tag": tag})
    profile["council_id"] = "council-a"
    profile_path.write_text(yaml.safe_dump(profile), encoding="utf-8")

    catalog_path = tmp_path / "catalog.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "councils": {
                    "council-a": {"config_file": "councils/council-a.yaml"},
                },
            }
        ),
        encoding="utf-8",
    )
    return catalog_path, profile_path


def _snapshot(intent_id: str, version: int, state: str = "approved") -> WorkflowSnapshot:
    return WorkflowSnapshot.capture(
        intent_id=intent_id,
        data={"state": state, "version": version},
        logical_version=version,
        state=state,
        is_terminal=state in {"approved", "denied", "expired"},
        expires_at=None,
        retire_after=datetime.now(UTC) + timedelta(seconds=300),
    )


def _evidence_writ(
    writ_id: str, *, council_id: str = "test-council", agent_id: str = "agent-1"
) -> WritOfExecution:
    return WritOfExecution(
        writ_id=writ_id,
        intent_hash="ab" * 32,
        command="echo ok",
        working_directory="/workspace",
        target_agent_id=agent_id,
        issued_at=1.0,
        expires_at=9999999999.0,
        max_executions=1,
        nonce="cd" * 32,
        council_id=council_id,
        threshold_used="unanimous",
        chairman_risk_level="low",
    )


class _IssuedWritStore:
    def __init__(self, *writ_ids: str) -> None:
        self.writs = {key: _evidence_writ(key).model_dump(mode="json") for key in writ_ids}

    async def get_writ(self, writ_id: str):
        return self.writs.get(writ_id)


def _signed_result(
    identity,
    *,
    council_id: str = "test-council",
    agent_id: str = "agent-1",
    writ_id: str = "writ-1",
    stdout: str = "ok\n",
) -> ExecutionResult:
    writ = _evidence_writ(writ_id, council_id=council_id, agent_id=agent_id)
    writ_blob = base64.b64encode(writ.model_dump_json().encode()).decode()
    result = ExecutionResult(
        executor_id=f"openshell:{identity.key_fingerprint[:16]}",
        writ_id=writ_id,
        success=True,
        exit_code=0,
        stdout=stdout,
        stderr="",
        duration_seconds=0.01,
        verification_stage="passed",
    )
    return certify_execution_result(
        writ_blob,
        result,
        identity,
        request_id=f"req-{writ_id}",
        command_shell=False,
        command_argv=["echo", "ok"],
    )


# ── Perf #1: Stat-gated CouncilRegistry reload ──────────────────────────────


@pytest.mark.asyncio
async def test_perf1_unchanged_steady_state_skips_lock_and_yaml_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path, _ = _write_catalog_with_profile(tmp_path)
    monkeypatch.setattr(registry_module, "_registries", {})
    reg = await get_registry(str(catalog_path))

    fingerprint_calls = 0
    load_calls = 0
    lock_acquires = 0

    def spy_fp(path: Path) -> str:
        nonlocal fingerprint_calls
        fingerprint_calls += 1
        return ""

    def spy_load(path: str):
        nonlocal load_calls
        load_calls += 1
        return load_council_catalog(path)

    orig_acquire = reg._reload_lock.acquire

    async def spy_acquire():
        nonlocal lock_acquires
        lock_acquires += 1
        return await orig_acquire()

    monkeypatch.setattr(registry_module, "_catalog_fingerprint", spy_fp)
    monkeypatch.setattr(registry_module, "load_council_catalog", spy_load)
    monkeypatch.setattr(reg._reload_lock, "acquire", spy_acquire)

    async with reg.request_scope():
        for _ in range(5):
            assert await reg.reload_if_changed() is False
            svc = await reg.get("council-a")
            assert svc.council_id == "council-a"
            await reg.service_for_propose(
                ProposeIntentInput(
                    agent_id="agent-1",
                    description="Read workspace contents for diagnostics",
                    target_resource="/workspace",
                    justification="Verify steady state",
                )
            )
            await reg.service_for_authorize(
                AuthorizeInput(
                    agent_id="agent-1",
                    command="pwd",
                    working_directory="/workspace",
                )
            )

    assert fingerprint_calls == 0
    assert load_calls == 0
    assert lock_acquires == 0
    await reg.aclose()


@pytest.mark.asyncio
async def test_perf1_same_size_rewrite_with_preserved_mtime_detected_via_ctime(
    tmp_path: Path,
) -> None:
    catalog_path = tmp_path / "catalog.yaml"
    # Pad values so both versions have identical byte lengths.
    v1_text = yaml.safe_dump(
        {
            "default_council_id": "council-a",
            "shared": _minimal_council_dict(metadata={"tag": "aaaa"}),
            "councils": {"council-a": {}},
        }
    )
    v2_text = yaml.safe_dump(
        {
            "default_council_id": "council-a",
            "shared": _minimal_council_dict(metadata={"tag": "bbbb"}),
            "councils": {"council-a": {}},
        }
    )
    assert len(v1_text.encode("utf-8")) == len(v2_text.encode("utf-8"))
    catalog_path.write_text(v1_text, encoding="utf-8")
    base_sec = int(os.stat(catalog_path).st_mtime)
    base_ns = base_sec * 1_000_000_000
    os.utime(catalog_path, ns=(base_ns, base_ns))
    st_before = os.stat(catalog_path)

    reg = CouncilRegistry(load_council_catalog(str(catalog_path)), catalog_path)
    async with reg.request_scope():
        svc1 = await reg.get("council-a")
        assert svc1._settings.metadata["tag"] == "aaaa"

        # Rewrite in-place with identical size and restore exact whole-second mtime.
        catalog_path.write_text(v2_text, encoding="utf-8")
        os.utime(catalog_path, ns=(base_ns, base_ns))
        st_after = os.stat(catalog_path)
        assert st_after.st_size == st_before.st_size
        assert st_after.st_mtime_ns == st_before.st_mtime_ns
        assert st_after.st_ctime_ns >= st_before.st_ctime_ns

        # Wait/advance if filesystem ctime granularity collided.
        if st_after.st_ctime_ns == st_before.st_ctime_ns:
            await asyncio.sleep(0.01)
            catalog_path.write_text(v2_text, encoding="utf-8")
            os.utime(catalog_path, ns=(base_ns, base_ns))

        assert await reg.reload_if_changed() is True
        svc2 = await reg.get("council-a")
        assert svc2 is not svc1
        assert svc2._settings.metadata["tag"] == "bbbb"

    await reg.aclose()


@pytest.mark.asyncio
async def test_perf1_referenced_profile_edit_detected_without_touching_catalog(
    tmp_path: Path,
) -> None:
    catalog_path, profile_path = _write_catalog_with_profile(tmp_path, tag="v1")
    reg = CouncilRegistry(load_council_catalog(str(catalog_path)), catalog_path)

    async with reg.request_scope():
        svc1 = await reg.get("council-a")
        assert svc1._settings.metadata["tag"] == "v1"
        assert await reg.reload_if_changed() is False

        profile = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
        profile["metadata"]["tag"] = "v2-direct-profile-edit"
        profile_path.write_text(yaml.safe_dump(profile), encoding="utf-8")

        assert await reg.reload_if_changed() is True
        svc2 = await reg.get("council-a")
        assert svc2 is not svc1
        assert svc2._settings.metadata["tag"] == "v2-direct-profile-edit"

    await reg.aclose()


def _mount_configmap(root: Path, files: dict[str, str], version: str) -> Path:
    directory = root / f"..{version}"
    directory.mkdir()
    for name, content in files.items():
        (directory / name).write_text(content, encoding="utf-8")
    staged = root / "..data_tmp"
    os.symlink(directory.name, staged)
    previous = os.readlink(root / "..data") if (root / "..data").is_symlink() else None
    os.replace(staged, root / "..data")
    for name in files:
        link = root / name
        if not link.is_symlink():
            os.symlink(f"..data/{name}", link)
    if previous:
        shutil.rmtree(root / previous)
    return root / "catalog.yaml"


@pytest.mark.asyncio
async def test_perf1_identical_configmap_remount_updates_stat_and_returns_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cm"
    root.mkdir()
    catalog_text = yaml.safe_dump(
        {
            "default_council_id": "council-a",
            "shared": _minimal_council_dict(metadata={"tag": "same"}),
            "councils": {"council-a": {}},
        }
    )
    catalog_path = _mount_configmap(root, {"catalog.yaml": catalog_text}, "v1")
    monkeypatch.setattr(registry_module, "_registries", {})
    reg = await get_registry(str(catalog_path))

    async with reg.request_scope():
        svc1 = await reg.get("council-a")
        gen_before = reg._generation
        sig_before = reg._stat_signature

        _mount_configmap(root, {"catalog.yaml": catalog_text}, "v2")
        assert await reg.reload_if_changed() is False
        assert reg._generation == gen_before
        assert reg._stat_signature != sig_before
        assert await reg.get("council-a") is svc1

        # Subsequent call is lock-free / load-free again.
        load_calls = 0

        def fail_if_loaded(_path: str):
            nonlocal load_calls
            load_calls += 1
            raise AssertionError("load_council_catalog should not run on unchanged remount")

        monkeypatch.setattr(registry_module, "load_council_catalog", fail_if_loaded)
        assert await reg.reload_if_changed() is False
        assert load_calls == 0

    await reg.aclose()


@pytest.mark.asyncio
async def test_perf1_mid_swap_invalid_yaml_preserves_prior_snapshot_and_fails_closed(
    tmp_path: Path,
) -> None:
    catalog_path, _ = _write_catalog_with_profile(tmp_path, tag="good")
    reg = CouncilRegistry(load_council_catalog(str(catalog_path)), catalog_path)

    async with reg.request_scope():
        svc_good = await reg.get("council-a")
        gen_good = reg._generation
        good_text = catalog_path.read_text(encoding="utf-8")

        catalog_path.write_text("councils: [broken", encoding="utf-8")
        with pytest.raises(yaml.YAMLError):
            await reg.get("council-a")

        assert reg._generation == gen_good
        assert reg._services["council-a"] is svc_good
        assert not reg._retired

        catalog_path.write_text(good_text, encoding="utf-8")
        assert await reg.get("council-a") is svc_good

    await reg.aclose()


# ── Perf #5: WorkflowRuntime concurrent reads & per-intent write lanes ──────


class _BarrierStore:
    def __init__(self, parties: int):
        self.barrier = threading.Barrier(parties, timeout=3.0)
        self.rows: dict[str, dict[str, Any]] = {}
        self.versions_by_intent: dict[str, list[int]] = {}
        self.active_by_intent: dict[str, int] = {}
        self.overlap_detected = False
        self._lock = threading.Lock()

    def get_workflow(self, intent_id: str):
        self.barrier.wait()
        return self.rows.get(intent_id)

    def upsert_snapshot(self, snapshot: WorkflowSnapshot) -> bool:
        with self._lock:
            cur = self.active_by_intent.get(snapshot.intent_id, 0)
            if cur > 0:
                self.overlap_detected = True
            self.active_by_intent[snapshot.intent_id] = cur + 1
        try:
            self.barrier.wait()
            with self._lock:
                self.versions_by_intent.setdefault(snapshot.intent_id, []).append(
                    snapshot.logical_version
                )
                self.rows[snapshot.intent_id] = snapshot.data()
            return True
        finally:
            with self._lock:
                self.active_by_intent[snapshot.intent_id] -= 1


@pytest.mark.asyncio
async def test_perf5_invalid_worker_counts_rejected() -> None:
    with pytest.raises(ValueError, match="read_workers"):
        WorkflowRuntime(None, capacity=4, read_workers=0)
    with pytest.raises(ValueError, match="write_workers"):
        WorkflowRuntime(None, capacity=4, write_workers=0)


@pytest.mark.asyncio
async def test_perf5_concurrent_reads_across_read_workers() -> None:
    store = _BarrierStore(parties=4)
    runtime = WorkflowRuntime(store, capacity=8, read_workers=4, write_workers=2)
    try:
        results = await asyncio.gather(
            *(runtime.read("get_workflow", f"intent-{idx}") for idx in range(4))
        )
        assert results == [None, None, None, None]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_perf5_concurrent_writes_across_distinct_intents() -> None:
    store = _BarrierStore(parties=4)
    runtime = WorkflowRuntime(store, capacity=8, read_workers=2, write_workers=4)
    try:
        for idx in range(4):
            runtime.enqueue(_snapshot(f"intent-{idx}", 1))
        flushed = await asyncio.gather(*(runtime.flush(f"intent-{idx}", 1) for idx in range(4)))
        assert flushed == [True, True, True, True]
        assert not store.overlap_detected
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_perf5_strict_ordering_and_coalescing_per_same_intent_id() -> None:
    class _OrderedStore:
        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()
            self.versions: list[int] = []
            self.in_flight = 0
            self.overlap = False
            self._lock = threading.Lock()

        def upsert_snapshot(self, snapshot: WorkflowSnapshot) -> bool:
            with self._lock:
                if self.in_flight > 0:
                    self.overlap = True
                self.in_flight += 1
            try:
                if snapshot.logical_version == 1:
                    self.entered.set()
                    assert self.release.wait(3.0)
                with self._lock:
                    self.versions.append(snapshot.logical_version)
                return True
            finally:
                with self._lock:
                    self.in_flight -= 1

        def get_workflow(self, intent_id: str):
            return None

    store = _OrderedStore()
    runtime = WorkflowRuntime(store, capacity=4, read_workers=2, write_workers=4)
    try:
        runtime.enqueue(_snapshot("same-intent", 1))
        await _wait_thread_event(store.entered)

        # Versions 2 and 3 must coalesce to 4 while v1 is executing; never run concurrently.
        runtime.enqueue(_snapshot("same-intent", 2))
        runtime.enqueue(_snapshot("same-intent", 3))
        runtime.enqueue(_snapshot("same-intent", 4))
        await asyncio.sleep(0.01)
        assert store.versions == []
        assert not store.overlap

        store.release.set()
        assert await runtime.flush("same-intent", 4) is True
        assert store.versions == [1, 4]
        assert not store.overlap
    finally:
        store.release.set()
        await runtime.aclose()


@pytest.mark.asyncio
async def test_perf5_cancelled_read_retains_gate_slot_until_worker_exits() -> None:
    class _BlockingReadStore:
        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()

        def get_workflow(self, intent_id: str):
            self.entered.set()
            assert self.release.wait(3.0)
            return {"intent_id": intent_id}

    store = _BlockingReadStore()
    runtime = WorkflowRuntime(store, capacity=4, read_workers=1, write_workers=1)
    cancelled_read = asyncio.create_task(runtime.read("get_workflow", "intent-a"))
    second: asyncio.Task[Any] | None = None
    closing: asyncio.Task[None] | None = None
    try:
        await _wait_thread_event(store.entered)

        cancelled_read.cancel()
        await asyncio.sleep(0.01)
        assert not cancelled_read.done()

        # Second read cannot enter worker while cancelled_read is still draining its gate slot.
        entered_second = False

        async def second_read():
            nonlocal entered_second
            res = await runtime.read("get_workflow", "intent-b")
            entered_second = True
            return res

        second = asyncio.create_task(second_read())
        closing = asyncio.create_task(runtime.aclose())
        await asyncio.sleep(0.02)
        assert not entered_second
        assert not closing.done()

        store.release.set()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_read
        with pytest.raises(RuntimeError, match="closed"):
            await second
        await closing
        assert runtime._read_executor._shutdown
    finally:
        store.release.set()
        for task in (cancelled_read, second, closing):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (cancelled_read, second, closing) if t is not None),
            return_exceptions=True,
        )
        await runtime.aclose()


@pytest.mark.asyncio
async def test_perf5_shared_4_slot_pool_contention_with_ledger_executor() -> None:
    # Simulate a 4-connection Postgres pool shared between WorkflowRuntime and _ledger_executor.
    pool: queue.Queue[int] = queue.Queue(maxsize=4)
    for conn_id in range(4):
        pool.put(conn_id)

    barrier = threading.Barrier(4, timeout=3.0)

    class _PooledWorkflowStore:
        def get_workflow(self, intent_id: str):
            conn = pool.get(timeout=0.5)
            try:
                barrier.wait()
                return {"intent_id": intent_id, "conn": conn}
            finally:
                pool.put(conn)

        def upsert_snapshot(self, snapshot: WorkflowSnapshot) -> bool:
            conn = pool.get(timeout=0.5)
            try:
                barrier.wait()
                return True
            finally:
                pool.put(conn)

    # Mirror CouncilService's postgres budget: max(2, 4 - 1) = 3 -> read=2, write=1.
    budget = max(2, 4 - 1)
    read_workers = max(1, (budget + 1) // 2)
    write_workers = max(1, budget // 2)
    assert read_workers == 2
    assert write_workers == 1

    runtime = WorkflowRuntime(
        _PooledWorkflowStore(),
        capacity=8,
        read_workers=read_workers,
        write_workers=write_workers,
    )
    svc = CouncilService(CouncilSettings(**_minimal_council_dict()))
    try:

        def ledger_append() -> int:
            conn = pool.get(timeout=0.5)
            try:
                barrier.wait()
                return conn
            finally:
                pool.put(conn)

        loop = asyncio.get_running_loop()
        runtime.enqueue(_snapshot("w-1", 1))
        r1 = runtime.read("get_workflow", "r-1")
        r2 = runtime.read("get_workflow", "r-2")
        w1 = runtime.flush("w-1", 1)
        l1 = loop.run_in_executor(svc._ledger_executor, ledger_append)

        res_r1, res_r2, res_w1, res_l1 = await asyncio.gather(r1, r2, w1, l1)
        assert res_r1 is not None and res_r2 is not None
        assert res_w1 is True
        assert isinstance(res_l1, int)
    finally:
        await runtime.aclose()
        await svc.aclose()


def test_perf5_council_service_postgres_worker_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = CouncilSettings(
        **{
            **_minimal_council_dict(),
            "storage": {
                "mode": "postgres",
                "dsn": "postgresql://user:pass@localhost:5432/nomos",  # pragma: allowlist secret
                "run_migrations_on_startup": False,
                "ledger_pool_min_size": 1,
                "ledger_pool_max_size": 4,
            },
        }
    )
    monkeypatch.setattr(CouncilService, "_build_postgres_ledger_storage", lambda self, cid: None)
    monkeypatch.setattr(CouncilService, "_build_workflow_store", lambda self: None)
    svc = CouncilService(settings)
    try:
        assert svc._workflow_runtime._read_workers == 2
        assert svc._workflow_runtime._write_workers == 1
        assert (
            svc._workflow_runtime._read_workers + svc._workflow_runtime._write_workers
            <= settings.storage.ledger_pool_max_size - 1
        )
    finally:
        asyncio.run(svc.aclose())


# ── Perf #6: Bounded concurrent certified evidence checks ───────────────────


@pytest.mark.asyncio
async def test_perf6_bounded_concurrency_and_order() -> None:
    identity = load_or_create_executor_identity()
    results = [_signed_result(identity, writ_id=f"writ-{i}", stdout=f"out-{i}\n") for i in range(8)]

    in_flight = 0
    max_seen = 0

    class _Store(_IssuedWritStore):
        async def get_trusted_executor(self, fingerprint: str):
            nonlocal in_flight, max_seen
            in_flight += 1
            max_seen = max(max_seen, in_flight)
            try:
                await asyncio.sleep(0.02)
                return {
                    "executor_id": f"openshell:{identity.key_fingerprint[:16]}",
                    "public_key_hex": identity.public_key_hex,
                    "key_fingerprint": identity.key_fingerprint,
                    "enabled": "1",
                }
            finally:
                in_flight -= 1

    store = _Store(*(f"writ-{i}" for i in range(8)))
    summaries, rendered, error = await verify_certified_evidence_batch(
        results,
        agent_id="agent-1",
        council_id="test-council",
        durable_getter=lambda: store,  # type: ignore[arg-type, return-value]
        max_concurrency=3,
    )
    assert error == ""
    assert max_seen == 3
    assert [s["writ_id"] for s in summaries] == [f"writ-{i}" for i in range(8)]
    assert len(rendered) == 8


@pytest.mark.asyncio
async def test_perf6_deterministic_accepted_prefix_and_first_input_order_error() -> None:
    id_ok = load_or_create_executor_identity()
    id_bad1 = load_or_create_executor_identity()
    id_bad3 = load_or_create_executor_identity()

    items = [
        _signed_result(id_ok, writ_id="writ-0"),
        _signed_result(id_bad1, writ_id="writ-1"),
        _signed_result(id_ok, writ_id="writ-2"),
        _signed_result(id_bad3, writ_id="writ-3"),
    ]

    class _Store(_IssuedWritStore):
        async def get_trusted_executor(self, fingerprint: str):
            # Make item 3 fail immediately, while items 0 & 1 finish later.
            if fingerprint == id_bad3.key_fingerprint:
                await asyncio.sleep(0.001)
                return {"enabled": "0", "public_key_hex": id_bad3.public_key_hex}
            if fingerprint == id_bad1.key_fingerprint:
                await asyncio.sleep(0.03)
                return None  # unregistered
            await asyncio.sleep(0.04)
            return {"enabled": "1", "public_key_hex": id_ok.public_key_hex}

    store = _Store("writ-0", "writ-2")
    summaries, rendered, error = await verify_certified_evidence_batch(
        items,
        agent_id="agent-1",
        council_id="test-council",
        durable_getter=lambda: store,  # type: ignore[arg-type, return-value]
        max_concurrency=4,
    )
    assert f"not registered: {id_bad1.key_fingerprint}" in error
    assert [s["writ_id"] for s in summaries] == ["writ-0"]
    assert len(rendered) == 1


@pytest.mark.asyncio
async def test_perf6_cancels_and_drains_siblings_on_exception_and_cancellation() -> None:
    identity = load_or_create_executor_identity()
    items = [_signed_result(identity, writ_id=f"writ-{i}") for i in range(4)]

    # 1) Sibling exception cancels and drains remaining siblings before raising.
    entered_exc = 0
    cleaned_exc = 0
    all_entered = asyncio.Event()

    class _ExceptionStore:
        async def get_trusted_executor(self, fingerprint: str):
            nonlocal entered_exc, cleaned_exc
            idx = entered_exc
            entered_exc += 1
            if entered_exc == 4:
                all_entered.set()
            try:
                if idx == 0:
                    await asyncio.wait_for(all_entered.wait(), timeout=3.0)
                    raise RuntimeError("redis failure")
                await asyncio.Event().wait()
            finally:
                cleaned_exc += 1

    store_exc = _ExceptionStore()
    with pytest.raises(RuntimeError, match="redis failure"):
        await verify_certified_evidence_batch(
            items,
            agent_id="agent-1",
            council_id="test-council",
            durable_getter=lambda: store_exc,  # type: ignore[arg-type, return-value]
            max_concurrency=4,
        )
    assert cleaned_exc == 4

    # 2) Caller cancellation cancels and drains all siblings before raising CancelledError.
    entered_cancel = 0
    cleaned_cancel = 0
    started = asyncio.Event()

    class _CancelStore:
        async def get_trusted_executor(self, fingerprint: str):
            nonlocal entered_cancel, cleaned_cancel
            entered_cancel += 1
            if entered_cancel == 4:
                started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned_cancel += 1

    store_cancel = _CancelStore()
    batch_task = asyncio.create_task(
        verify_certified_evidence_batch(
            items,
            agent_id="agent-1",
            council_id="test-council",
            durable_getter=lambda: store_cancel,  # type: ignore[arg-type, return-value]
            max_concurrency=4,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=3.0)
        batch_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await batch_task
        assert cleaned_cancel == 4
    finally:
        if not batch_task.done():
            batch_task.cancel()
        await asyncio.gather(batch_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_perf6_missing_durable_store_fails_closed() -> None:
    identity = load_or_create_executor_identity()
    items = [_signed_result(identity, writ_id="writ-0")]
    summaries, rendered, error = await verify_certified_evidence_batch(
        items,
        agent_id="agent-1",
        council_id="test-council",
        durable_getter=lambda: None,
        max_concurrency=4,
    )
    assert summaries == []
    assert rendered == []
    assert "Redis is unavailable" in error


@pytest.mark.asyncio
async def test_perf1_mid_reload_stat_drift_retries_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path, profile_path = _write_catalog_with_profile(tmp_path, tag="v1")
    registry = await get_registry(str(catalog_path))
    monkeypatch.setattr(registry_module, "_registries", {})

    # First drift resolves cleanly on retry; persistent drift fails closed.
    profile_v2 = _minimal_council_dict(metadata={"tag": "v2"})
    profile_v2["council_id"] = "council-a"
    profile_path.write_text(yaml.safe_dump(profile_v2), encoding="utf-8")

    real_load = registry_module.load_council_catalog
    calls = 0

    def drifting_load(path_str: str):
        nonlocal calls
        calls += 1
        result = real_load(path_str)
        if calls == 1:
            # Mutate profile between _read_candidate_state and post-load stat recheck.
            profile_v3 = _minimal_council_dict(metadata={"tag": "v3"})
            profile_v3["council_id"] = "council-a"
            profile_path.write_text(yaml.safe_dump(profile_v3), encoding="utf-8")
        return result

    monkeypatch.setattr(registry_module, "load_council_catalog", drifting_load)
    assert await registry.reload_if_changed() is True
    assert calls == 2
    assert registry._catalog.get("council-a").metadata == {"tag": "v3"}

    # Persistent drift across all 3 attempts raises RuntimeError and preserves v3 snapshot.
    profile_v4 = _minimal_council_dict(metadata={"tag": "v4"})
    profile_v4["council_id"] = "council-a"
    profile_path.write_text(yaml.safe_dump(profile_v4), encoding="utf-8")
    calls_fail = 0

    def always_drifting_load(path_str: str):
        nonlocal calls_fail
        calls_fail += 1
        result = real_load(path_str)
        profile_next = _minimal_council_dict(metadata={"tag": f"drift-{calls_fail}"})
        profile_next["council_id"] = "council-a"
        profile_path.write_text(yaml.safe_dump(profile_next), encoding="utf-8")
        return result

    monkeypatch.setattr(registry_module, "load_council_catalog", always_drifting_load)
    with pytest.raises(RuntimeError, match="concurrently during reload"):
        await registry.reload_if_changed()
    assert calls_fail == 3
    assert registry._catalog.get("council-a").metadata == {"tag": "v3"}
    await registry.aclose()


@pytest.mark.asyncio
async def test_perf1_symlinked_catalog_watches_resolved_profile_dir(tmp_path: Path) -> None:
    release_dir = tmp_path / "release"
    release_dir.mkdir()
    real_profile = release_dir / "profile.yaml"
    prof = _minimal_council_dict(metadata={"version": "older"})
    prof["council_id"] = "council-a"
    real_profile.write_text(yaml.safe_dump(prof), encoding="utf-8")

    real_catalog = release_dir / "catalog.yaml"
    real_catalog.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "councils": {"council-a": {"config_file": "profile.yaml"}},
            }
        ),
        encoding="utf-8",
    )

    # Unrelated sibling profile next to the symlink must NOT shadow release/profile.yaml.
    distractor_profile = tmp_path / "profile.yaml"
    distractor = _minimal_council_dict(metadata={"version": "distractor"})
    distractor["council_id"] = "council-a"
    distractor_profile.write_text(yaml.safe_dump(distractor), encoding="utf-8")

    symlink_catalog = tmp_path / "catalog.yaml"
    os.symlink(real_catalog, symlink_catalog)

    reg = await get_registry(str(symlink_catalog))
    try:
        async with reg.request_scope():
            svc1 = await reg.get("council-a")
            assert svc1._settings.metadata["version"] == "older"

            updated = _minimal_council_dict(metadata={"version": "newer"})
            updated["council_id"] = "council-a"
            real_profile.write_text(yaml.safe_dump(updated), encoding="utf-8")

            assert await reg.reload_if_changed() is True
            svc2 = await reg.get("council-a")
            assert svc2._settings.metadata["version"] == "newer"
    finally:
        await reg.aclose()


@pytest.mark.asyncio
async def test_perf5_saturated_worker_coalesces_pending_snapshots_before_pop() -> None:
    class _SatStore:
        def __init__(self):
            self.a_entered = threading.Event()
            self.a_release = threading.Event()
            self.written: list[tuple[str, int]] = []
            self._lock = threading.Lock()

        def upsert_snapshot(self, snapshot: WorkflowSnapshot) -> bool:
            if snapshot.intent_id == "A":
                self.a_entered.set()
                assert self.a_release.wait(3.0)
            with self._lock:
                self.written.append((snapshot.intent_id, snapshot.logical_version))
            return True

        def get_workflow(self, intent_id: str):
            return None

    store = _SatStore()
    runtime = WorkflowRuntime(store, capacity=4, read_workers=1, write_workers=1)
    try:
        runtime.enqueue(_snapshot("A", 1))
        await _wait_thread_event(store.a_entered)

        runtime.enqueue(_snapshot("B", 1))
        await asyncio.sleep(0.01)  # B's lane reaches _write_gate before popping
        runtime.enqueue(_snapshot("B", 2))
        runtime.enqueue(_snapshot("B", 3))

        store.a_release.set()
        assert await runtime.flush("A", 1) is True
        assert await runtime.flush("B", 3) is True
        assert store.written == [("A", 1), ("B", 3)]
    finally:
        store.a_release.set()
        await runtime.aclose()


@pytest.mark.asyncio
async def test_perf5_multi_worker_cancelled_reads_retain_slots_until_drain() -> None:
    class _MultiGateStore:
        def __init__(self):
            self.entered = 0
            self.all_entered = threading.Event()
            self.release = threading.Event()
            self._lock = threading.Lock()

        def get_workflow(self, intent_id: str):
            with self._lock:
                self.entered += 1
                if self.entered == 4:
                    self.all_entered.set()
            assert self.release.wait(3.0)
            return {"intent_id": intent_id}

    store = _MultiGateStore()
    runtime = WorkflowRuntime(store, capacity=8, read_workers=4, write_workers=1)
    tasks = [asyncio.create_task(runtime.read("get_workflow", f"k-{i}")) for i in range(4)]
    fifth_task: asyncio.Task[Any] | None = None
    closing: asyncio.Task[None] | None = None
    try:
        await _wait_thread_event(store.all_entered)

        for task in tasks:
            task.cancel()
        await asyncio.sleep(0.01)

        # 5th read cannot acquire a slot while the 4 cancelled reads are draining workers.
        fifth_done = False

        async def fifth():
            nonlocal fifth_done
            res = await runtime.read("get_workflow", "k-4")
            fifth_done = True
            return res

        fifth_task = asyncio.create_task(fifth())
        closing = asyncio.create_task(runtime.aclose())
        await asyncio.sleep(0.02)
        assert not fifth_done
        assert not closing.done()

        store.release.set()
        for task in tasks:
            with pytest.raises(asyncio.CancelledError):
                await task
        with pytest.raises(RuntimeError, match="closed"):
            await fifth_task
        await closing
    finally:
        store.release.set()
        for task in [*tasks, fifth_task, closing]:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in [*tasks, fifth_task, closing] if t is not None),
            return_exceptions=True,
        )
        await runtime.aclose()


@pytest.mark.asyncio
async def test_perf6_input_order_error_beats_later_faster_exception() -> None:
    ident_ok = load_or_create_executor_identity()
    ident_disabled = load_or_create_executor_identity()
    ident_exc = load_or_create_executor_identity()

    items = [
        _signed_result(ident_ok, writ_id="w-0"),
        _signed_result(ident_disabled, writ_id="w-1"),
        _signed_result(ident_exc, writ_id="w-2"),
    ]
    pub_ok = items[0].evidence.public_key_hex
    pub_dis = items[1].evidence.public_key_hex

    class _OrderedRaceStore(_IssuedWritStore):
        async def get_trusted_executor(self, fingerprint: str):
            if fingerprint == ident_ok.key_fingerprint:
                return {"enabled": "1", "public_key_hex": pub_ok}
            if fingerprint == ident_disabled.key_fingerprint:
                await asyncio.sleep(0.05)
                return {"enabled": "0", "public_key_hex": pub_dis}
            raise RuntimeError("transient faster store error at index 2")

    store = _OrderedRaceStore("w-0")
    summaries, rendered, error = await verify_certified_evidence_batch(
        items,
        agent_id="agent-1",
        council_id="test-council",
        durable_getter=lambda: store,  # type: ignore[arg-type, return-value]
        max_concurrency=3,
    )
    assert len(summaries) == 1
    assert len(rendered) == 1
    assert summaries[0]["writ_id"] == "w-0"
    assert "disabled" in error


@pytest.mark.asyncio
async def test_perf6_earlier_error_cancels_and_drains_slow_later_item_promptly() -> None:
    ident_disabled = load_or_create_executor_identity()
    ident_slow = load_or_create_executor_identity()

    items = [
        _signed_result(ident_disabled, writ_id="w-0"),
        _signed_result(ident_slow, writ_id="w-1"),
    ]
    pub_dis = items[0].evidence.public_key_hex
    slow_cleaned = asyncio.Event()

    class _SlowSiblingStore:
        async def get_trusted_executor(self, fingerprint: str):
            if fingerprint == ident_disabled.key_fingerprint:
                return {"enabled": "0", "public_key_hex": pub_dis}
            try:
                await asyncio.sleep(30.0)
            finally:
                slow_cleaned.set()
            return None

    store = _SlowSiblingStore()
    summaries, rendered, error = await asyncio.wait_for(
        verify_certified_evidence_batch(
            items,
            agent_id="agent-1",
            council_id="test-council",
            durable_getter=lambda: store,  # type: ignore[arg-type, return-value]
            max_concurrency=2,
        ),
        timeout=1.0,
    )
    assert summaries == []
    assert rendered == []
    assert "disabled" in error
    assert slow_cleaned.is_set()


def test_management_list_councils_uses_single_catalog_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nomos.service.management import CatalogManagementService
    from nomos.service.schemas import CouncilListInput

    catalog_path, _ = _write_catalog_with_profile(tmp_path, tag="snap-1")
    svc = CatalogManagementService(str(catalog_path))
    load_calls = 0
    real_load = type(svc._store).load_catalog

    def counted_load(self):
        nonlocal load_calls
        load_calls += 1
        return real_load(self)

    monkeypatch.setattr(type(svc._store), "load_catalog", counted_load)
    out = svc.list_councils(CouncilListInput())
    assert out.success is True
    assert out.default_council_id == "council-a"
    assert len(out.councils) == 1
    assert load_calls == 1


@pytest.mark.asyncio
async def test_perf1_get_registry_bootstrap_rollback_aba_does_not_skew_stat_and_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A->B->A symlink swap during get_registry must not pair catalog A/B with skewed stat."""
    import nomos.service.registry as registry_module
    from nomos.service.registry import _registries, get_registry

    dir_a = tmp_path / "data_a"
    dir_b = tmp_path / "data_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "catalog.yaml").write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "shared": _minimal_council_dict(metadata={"tag": "version-a"}),
                "councils": {"council-a": {}},
            }
        ),
        encoding="utf-8",
    )
    (dir_b / "catalog.yaml").write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "shared": _minimal_council_dict(metadata={"tag": "version-b"}),
                "councils": {"council-a": {}},
            }
        ),
        encoding="utf-8",
    )

    mount_link = tmp_path / "..data"
    mount_link.symlink_to(dir_a, target_is_directory=True)
    catalog_link = tmp_path / "catalog.yaml"
    catalog_link.symlink_to(mount_link / "catalog.yaml")

    real_read_state = registry_module._read_candidate_state
    real_default_load = registry_module._default_load_council_catalog
    calls = 0

    def swap_during_initial_read(
        path: Path, *, strict_yaml: bool = False, read_path: Path | None = None
    ):
        nonlocal calls
        calls += 1
        result = real_read_state(path, strict_yaml=strict_yaml, read_path=read_path)
        if calls == 1:
            # Move ..data -> B before attempt 1 finishes.
            tmp_link = tmp_path / "..data.tmp"
            tmp_link.symlink_to(dir_b, target_is_directory=True)
            os.replace(tmp_link, mount_link)
        elif calls == 2:
            # Roll back ..data -> A before the bootstrap retry completes.
            tmp_link = tmp_path / "..data.tmp"
            tmp_link.symlink_to(dir_a, target_is_directory=True)
            os.replace(tmp_link, mount_link)
        return result

    monkeypatch.setattr(registry_module, "_read_candidate_state", swap_during_initial_read)
    monkeypatch.setattr(registry_module, "_default_load_council_catalog", real_default_load)

    key = Path(os.path.abspath(catalog_link))
    _registries.pop(key, None)
    reg = await get_registry(str(catalog_link))
    try:
        # Immediately after bootstrap (before any reload_if_changed), catalog, stat_signature,
        # and fingerprint must describe the exact same snapshot.
        assert reg._stat_signature is not None
        paired_path = Path(reg._stat_signature[0][1])
        paired_bytes = paired_path.read_bytes()
        paired_tag = "version-a" if dir_a in paired_path.parents else "version-b"
        assert reg._catalog.get("council-a").metadata["tag"] == paired_tag
        assert reg._fingerprint == registry_module._fingerprint_from_raw(
            catalog_link,
            paired_bytes,
            yaml.safe_load(paired_bytes),
            (),
            base_dir_override=paired_path.parent,
        )

        async with reg.request_scope():
            await reg.reload_if_changed()
            svc_a = await reg.get("council-a")
            assert svc_a._settings.metadata["tag"] == "version-a"

            tmp_link = tmp_path / "..data.tmp"
            tmp_link.symlink_to(dir_b, target_is_directory=True)
            os.replace(tmp_link, mount_link)
            await reg.reload_if_changed()
            svc_b = await reg.get("council-a")
            assert svc_b._settings.metadata["tag"] == "version-b"
    finally:
        await reg.aclose()
        _registries.pop(key, None)


@pytest.mark.asyncio
async def test_perf1_reload_if_changed_retries_transient_oserror_during_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reload_if_changed retries transient OSError when a rotated ConfigMap dir vanishes."""
    import nomos.service.registry as registry_module

    dir_a = tmp_path / "data_a"
    dir_b = tmp_path / "data_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "catalog.yaml").write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "shared": _minimal_council_dict(metadata={"tag": "v1"}),
                "councils": {"council-a": {}},
            }
        ),
        encoding="utf-8",
    )
    (dir_b / "catalog.yaml").write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "shared": _minimal_council_dict(metadata={"tag": "v2"}),
                "councils": {"council-a": {}},
            }
        ),
        encoding="utf-8",
    )

    mount_link = tmp_path / "..data"
    mount_link.symlink_to(dir_a, target_is_directory=True)
    catalog_link = tmp_path / "catalog.yaml"
    catalog_link.symlink_to(mount_link / "catalog.yaml")

    reg = CouncilRegistry(load_council_catalog(str(catalog_link)), catalog_link)
    try:
        tmp_link = tmp_path / "..data.tmp"
        tmp_link.symlink_to(dir_b, target_is_directory=True)
        os.replace(tmp_link, mount_link)

        real_load = registry_module._default_load_council_catalog
        calls = 0

        def transient_load(path: str):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FileNotFoundError("simulated vanished ConfigMap dir")
            return real_load(path)

        monkeypatch.setattr(registry_module, "load_council_catalog", transient_load)
        monkeypatch.setattr(registry_module, "_default_load_council_catalog", transient_load)

        async with reg.request_scope():
            assert await reg.reload_if_changed() is True
            svc = await reg.get("council-a")
            assert svc._settings.metadata["tag"] == "v2"
            assert calls == 2
    finally:
        await reg.aclose()


@pytest.mark.asyncio
async def test_authorize_observer_failure_does_not_hide_writ_or_log_secret(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom_observer(output: AuthorizeOutput) -> None:
        writ = output.writ
        output.writ = None
        raise RuntimeError(f"observer leaked writ={writ}")

    settings = CouncilSettings.model_validate(
        {"council_id": "council-a", **_minimal_council_dict()}
    )
    service = CouncilService(settings, on_authorize_output=boom_observer)
    expected = AuthorizeOutput(
        api_version="v2",
        council_id="council-a",
        status="approved",
        decision_id="dec-123",
        writ="SECRET-WRIT-CANARY",
    )

    async def fake_authorize(
        self: CouncilService,
        input_data: AuthorizeInput,
        enable_debate: bool = False,
        max_debate_rounds: int = 1,
    ) -> AuthorizeOutput:
        return expected

    monkeypatch.setattr(CouncilService, "_authorize", fake_authorize)
    monkeypatch.setattr(
        "nomos.auth.writ_factory.WritFactory.writ_expired",
        staticmethod(lambda _writ: False),
    )

    try:
        with caplog.at_level("WARNING"):
            result = await service.authorize(
                AuthorizeInput(
                    api_version="v2",
                    agent_id="agent-1",
                    council_id="council-a",
                    command="/bin/ls",
                    justification="list directory contents safely",
                    working_directory="/workspace",
                )
            )
        assert result == expected
        assert result.writ == "SECRET-WRIT-CANARY"
        assert "SECRET-WRIT-CANARY" not in caplog.text
        assert "dec-123" in caplog.text
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_registry_symlink_traversal_ref_path_watches_loaded_target_file(
    tmp_path: Path,
) -> None:
    decoy_dir = tmp_path / "base"
    real_b = tmp_path / "target_b"
    real_c = tmp_path / "target_c"
    (real_b / "sub").mkdir(parents=True)
    (real_c / "sub").mkdir(parents=True)
    decoy_dir.mkdir(parents=True)

    # Decoy file matches abspath(base/link/../profile.yaml), whereas real OS traversal opens
    # target_b/profile.yaml (and target_c/profile.yaml after repointing `link`).
    (decoy_dir / "profile.yaml").write_text(
        yaml.safe_dump(
            {"council_id": "council-a", **_minimal_council_dict(metadata={"tag": "decoy"})}
        ),
        encoding="utf-8",
    )
    b_profile = real_b / "profile.yaml"
    b_profile.write_text(
        yaml.safe_dump(
            {"council_id": "council-a", **_minimal_council_dict(metadata={"tag": "b1"})}
        ),
        encoding="utf-8",
    )
    c_profile = real_c / "profile.yaml"
    c_profile.write_text(
        yaml.safe_dump(
            {"council_id": "council-a", **_minimal_council_dict(metadata={"tag": "c1"})}
        ),
        encoding="utf-8",
    )

    link = decoy_dir / "link"
    link.symlink_to(real_b / "sub", target_is_directory=True)
    catalog_path = decoy_dir / "catalog.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "councils": {"council-a": {"config_file": "link/../profile.yaml"}},
            }
        ),
        encoding="utf-8",
    )

    reg = CouncilRegistry(load_council_catalog(str(catalog_path)), catalog_path)
    try:
        async with reg.request_scope():
            svc = await reg.get("council-a")
            assert svc._settings.metadata["tag"] == "b1"

            # Edit the OS-traversed profile (target_b/profile.yaml) -> reload must notice.
            b_profile.write_text(
                yaml.safe_dump(
                    {"council_id": "council-a", **_minimal_council_dict(metadata={"tag": "b2"})}
                ),
                encoding="utf-8",
            )
            assert await reg.reload_if_changed() is True
            svc_b2 = await reg.get("council-a")
            assert svc_b2._settings.metadata["tag"] == "b2"

            # Repoint symlink -> target_c/sub -> reload must notice and load target_c/profile.yaml.
            tmp_link = decoy_dir / "link.tmp"
            tmp_link.symlink_to(real_c / "sub", target_is_directory=True)
            os.replace(tmp_link, link)
            assert await reg.reload_if_changed() is True
            svc_c1 = await reg.get("council-a")
            assert svc_c1._settings.metadata["tag"] == "c1"
    finally:
        await reg.aclose()


@pytest.mark.asyncio
async def test_registry_reload_rechecks_closed_after_worker_await(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path = tmp_path / "catalog.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "shared": _minimal_council_dict(metadata={"tag": "v1"}),
                "councils": {"council-a": {}},
            }
        ),
        encoding="utf-8",
    )
    reg = CouncilRegistry(load_council_catalog(str(catalog_path)), catalog_path)
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "shared": _minimal_council_dict(metadata={"tag": "v2"}),
                "councils": {"council-a": {}},
            }
        ),
        encoding="utf-8",
    )

    entered = threading.Event()
    release = threading.Event()
    real_loader = reg._load_candidate_snapshot

    def blocking_loader():
        entered.set()
        assert release.wait(3.0)
        return real_loader()

    monkeypatch.setattr(reg, "_load_candidate_snapshot", blocking_loader)
    reload_task = asyncio.create_task(reg.reload_if_changed())
    try:
        await _wait_thread_event(entered)
        initial_generation = reg._generation
        await reg.aclose()
        release.set()
        with pytest.raises(RuntimeError, match="closed"):
            await reload_task
        assert reg._closed is True
        # aclose incremented generation once; stale reload must not mutate after close.
        assert reg._generation == initial_generation + 1
        assert reg._catalog.get("council-a").metadata["tag"] == "v1"
    finally:
        release.set()
        if not reload_task.done():
            reload_task.cancel()
        await asyncio.gather(reload_task, return_exceptions=True)
        await reg.aclose()


@pytest.mark.asyncio
async def test_registry_late_trace_observer_applies_to_cached_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nomos.service.registry import _registries, get_registry

    catalog_path, _ = _write_catalog_with_profile(tmp_path, tag="obs-1")
    monkeypatch.setattr(registry_module, "_registries", {})
    monkeypatch.setattr(
        "nomos.auth.writ_factory.WritFactory.writ_expired",
        staticmethod(lambda _writ: False),
    )

    async def _noop_init_stores(self: CouncilService) -> None:
        return None

    monkeypatch.setattr(CouncilService, "init_stores", _noop_init_stores)
    observed: list[AuthorizeOutput] = []

    reg1 = await get_registry(str(catalog_path))
    try:
        async with reg1.request_scope():
            svc1 = await reg1.get("council-a")

        reg2 = await get_registry(
            str(catalog_path),
            on_authorize_output=observed.append,
        )
        assert reg2 is reg1
        expected = AuthorizeOutput(
            api_version="v2",
            council_id="council-a",
            status="approved",
            decision_id="dec-cached",
            writ="writ-cached",
        )

        async def fake_authorize(
            self: CouncilService,
            input_data: AuthorizeInput,
            enable_debate: bool = False,
            max_debate_rounds: int = 1,
        ) -> AuthorizeOutput:
            return expected

        monkeypatch.setattr(CouncilService, "_authorize", fake_authorize)

        async with reg2.request_scope():
            svc2 = await reg2.get("council-a")
            assert svc2 is svc1
            await svc2.authorize(
                AuthorizeInput(
                    api_version="v2",
                    agent_id="agent-1",
                    council_id="council-a",
                    command="/bin/ls",
                    justification="list workspace contents",
                    working_directory="/workspace",
                )
            )
        assert observed == [expected]
    finally:
        await reg1.aclose()
        _registries.clear()
