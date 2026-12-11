# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Loop-owned, bounded immutable workflow outbox. No worker sees live state."""

from __future__ import annotations

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from functools import partial
from typing import Any

import anyio

from nomos.level_0.types.workflow_snapshot import WorkflowSnapshot

logger = logging.getLogger(__name__)


async def drain(future):
    """Cancellation never releases a store lease before its worker finishes."""
    cancellation: asyncio.CancelledError | None = None
    while True:
        try:
            # A cancelled anyio scope raises again at every await; shield the
            # wait once cancellation is seen, or this loop spins until done.
            with anyio.CancelScope(shield=cancellation is not None):
                result = await asyncio.shield(future)
            if cancellation is not None:
                # The caller's own cancellation, so the scope that issued it
                # still recognises it.
                raise cancellation
            return result
        except asyncio.CancelledError as exc:
            cancellation = exc
            if future.done():
                # Consume errors, but cancellation remains the caller's outcome.
                if not future.cancelled():
                    future.exception()
                raise
        except Exception:
            if cancellation is None:
                raise
            # The work failed after the caller was cancelled. The failure has
            # been retrieved; cancellation remains the caller's outcome.
            raise cancellation from None


class WorkflowRuntime:
    """Bounded concurrent read pool and per-intent serialized write lanes.

    enqueue is synchronous and must run on the owning loop. flush waits for the
    requested version's attempt, not unrelated intents. A false receipt is never
    sufficient for eviction: a rejected CAS is reconciled against exact content.
    """

    def __init__(
        self,
        store: Any,
        *,
        capacity: int,
        read_workers: int = 4,
        write_workers: int = 4,
    ):
        if capacity < 1:
            raise ValueError("workflow capacity must be positive")
        if read_workers < 1:
            raise ValueError("workflow read_workers must be positive")
        if write_workers < 1:
            raise ValueError("workflow write_workers must be positive")
        self.store = store
        self.capacity = capacity
        self._read_workers = read_workers
        self._write_workers = write_workers
        self._pending: dict[str, WorkflowSnapshot] = {}
        self._scheduled: set[str] = set()
        self._lanes: dict[str, asyncio.Task[None]] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._latest: dict[str, int] = {}
        self._attempted: dict[str, int] = {}
        self._durable: dict[str, int] = {}
        self._write_executor = ThreadPoolExecutor(
            max_workers=write_workers, thread_name_prefix="workflow-write"
        )
        self._write_gate = asyncio.Semaphore(write_workers)
        self._read_executor = ThreadPoolExecutor(
            max_workers=read_workers, thread_name_prefix="workflow-read"
        )
        self._read_gate = asyncio.Semaphore(read_workers)
        self._read_waiters = 0
        self._closed = False
        self._close_task: asyncio.Task | None = None

    def enqueue(self, snapshot: WorkflowSnapshot) -> None:
        if self._closed:
            raise RuntimeError("workflow runtime closed")
        key = snapshot.intent_id
        if snapshot.logical_version <= self._latest.get(key, 0):
            raise ValueError("workflow snapshot versions must increase")
        if key not in self._scheduled:
            if len(self._scheduled) >= self.capacity:
                raise RuntimeError("workflow outbox capacity exceeded")
            self._scheduled.add(key)
        self._latest[key] = snapshot.logical_version
        previous = self._pending.get(key)
        if previous is None or snapshot.logical_version > previous.logical_version:
            self._pending[key] = snapshot
        self._events.setdefault(key, asyncio.Event()).clear()
        lane = self._lanes.get(key)
        if lane is None or lane.done():
            self._lanes[key] = asyncio.create_task(
                self._run_lane(key), name=f"workflow-outbox-{key}"
            )

    def _write(self, snapshot: WorkflowSnapshot) -> bool:
        if self.store is None:
            return False
        if self.store.upsert_snapshot(snapshot):
            return True
        # A lost acknowledgement/retry may see the exact same version. Never
        # count a stale, conflicting, or terminal-preserving rejection as saved.
        return (
            json.dumps(
                self.store.get_workflow(snapshot.intent_id), sort_keys=True, separators=(",", ":")
            )
            == snapshot.payload_json
        )

    async def _run_lane(self, key: str) -> None:
        try:
            while key in self._pending:
                async with self._write_gate:
                    snapshot = self._pending.pop(key, None)
                    if snapshot is None:
                        break
                    try:
                        saved = await drain(
                            asyncio.get_running_loop().run_in_executor(
                                self._write_executor, self._write, snapshot
                            )
                        )
                    except Exception:
                        logger.warning("workflow snapshot persistence failed")
                        saved = False
                    self._attempted[key] = snapshot.logical_version
                    if saved:
                        self._durable[key] = snapshot.logical_version
                    event = self._events.get(key)
                    if event is not None:
                        event.set()
        finally:
            self._lanes.pop(key, None)
            if key not in self._pending:
                self._scheduled.discard(key)
            elif not self._closed:
                self._lanes[key] = asyncio.create_task(
                    self._run_lane(key), name=f"workflow-outbox-{key}"
                )

    async def flush(self, intent_id: str, version: int) -> bool:
        while self._attempted.get(intent_id, 0) < version:
            event = self._events.get(intent_id)
            if event is None or intent_id not in self._scheduled:
                return False
            event.clear()
            await event.wait()
        return self.is_durable(intent_id, version)

    def is_durable(self, intent_id: str, version: int) -> bool:
        return self._durable.get(intent_id, 0) >= version

    def forget(self, intent_id: str) -> None:
        if intent_id in self._scheduled:
            raise RuntimeError("cannot forget a pending workflow snapshot")
        self._latest.pop(intent_id, None)
        self._attempted.pop(intent_id, None)
        self._durable.pop(intent_id, None)
        self._events.pop(intent_id, None)

    def pending(self, intent_id: str) -> bool:
        return intent_id in self._scheduled

    async def read(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if self._closed:
            raise RuntimeError("workflow runtime closed")
        if self.store is None:
            return None
        if self._read_waiters >= self.capacity:
            raise RuntimeError("workflow status read capacity exceeded")
        self._read_waiters += 1
        try:
            async with self._read_gate:
                if self._closed:
                    raise RuntimeError("workflow runtime closed")
                future = asyncio.get_running_loop().run_in_executor(
                    self._read_executor, partial(getattr(self.store, method), *args, **kwargs)
                )
                return await drain(future)
        finally:
            self._read_waiters -= 1

    async def aclose(self) -> None:
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._close())
        await drain(self._close_task)

    async def _close(self) -> None:
        while self._lanes:
            await asyncio.gather(*tuple(self._lanes.values()), return_exceptions=True)
        # Requests queued before close recheck _closed after acquiring a gate permit;
        # holding all read_workers permits simultaneously ensures every in-flight read finished.
        async with AsyncExitStack() as stack:
            for _ in range(self._read_workers):
                await stack.enter_async_context(self._read_gate)
        self._write_executor.shutdown(wait=True)
        self._read_executor.shutdown(wait=True)
