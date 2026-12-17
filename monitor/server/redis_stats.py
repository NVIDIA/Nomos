# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Redis-stream stats reader for the monitor.

Post-gateway the monitor is no longer inline on /mcp, so the council is the sole
stats producer (XADD to a capped stream — see nomos/service/telemetry.py). This
reader rebuilds the metrics Snapshot from that stream on each request by replaying
the windowed entries into a FRESH MetricsRegistry. Being stateless per request, N
monitor replicas all render an identical view from the shared stream.

See docs/proposals/13_council_stats_via_redis.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from monitor.server.metrics import (
    DEFAULT_HISTORY_LIMIT,
    DEFAULT_WINDOW_SECONDS,
    MetricsRegistry,
)

if TYPE_CHECKING:
    import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

# The dashboard polls three endpoints at 1 Hz per open tab. One replay per
# second serves all of them instead of re-parsing the stream for each call.
REPLAY_TTL_SECONDS = 1.0
MAX_REPLAYED_REFUSALS = 100


class RedisStatsUnavailableError(RuntimeError):
    """Monitor could not initialize the Redis reader or read its telemetry stream."""


def _entry_ts_seconds(entry_id: str) -> float:
    """Redis stream IDs are '<ms>-<seq>'; return the millisecond part as seconds."""
    try:
        return int(entry_id.split("-", 1)[0]) / 1000.0
    except (ValueError, AttributeError, IndexError):
        return 0.0


class RedisStatsReader:
    """Builds a metrics Snapshot by replaying a council telemetry Redis stream."""

    def __init__(
        self,
        client: aioredis.Redis,
        *,
        stream: str,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        history_limit: int = DEFAULT_HISTORY_LIMIT,
    ):
        self._client = client
        self._stream = stream
        self._window_seconds = window_seconds
        self._history_limit = history_limit
        self._cached: MetricsRegistry | None = None
        self._cached_at: float | None = None
        self._replay_lock = asyncio.Lock()
        self._error = ""
        self._last_success = 0.0
        self._records = 0
        self._skipped = 0

    def status(self) -> dict[str, Any]:
        """Whether the last read of the stream worked, and when one last did."""
        return {
            "source": "redis",
            "stream": self._stream,
            "ok": False if self._error else True if self._last_success else None,
            "error": self._error,
            "partial": bool(self._error) and self._cached is not None,
            "last_success_ms": int(self._last_success * 1000.0) if self._last_success else None,
            "records": self._records,
            "skipped_records": self._skipped,
        }

    async def snapshot(self) -> Any:
        """Snapshot of the replayed stream (see `registry`)."""
        return await (await self.registry()).snapshot()

    async def registry(self) -> MetricsRegistry:
        """Replay the most-recent stream entries into a fresh registry.

        Every dashboard endpoint (metrics, recent requests, CSV export) reads this
        one registry so they agree with each other. Cache both successful reads
        and connection failures for REPLAY_TTL_SECONDS. A failed read cannot
        establish that the stream is empty.
        """
        async with self._replay_lock:
            if self._cached_at is None or time.monotonic() - self._cached_at >= REPLAY_TTL_SECONDS:
                self._cached = await self._replay()
                self._cached_at = time.monotonic()
            if self._cached is None:
                raise RedisStatsUnavailableError("Redis telemetry is unavailable")
            return self._cached

    async def _replay(self) -> MetricsRegistry | None:
        try:
            # Newest first, capped at history_limit; "totals" ≈ last N entries.
            entries = await self._client.xrevrange(self._stream, count=self._history_limit)
        except Exception as exc:
            self._error = type(exc).__name__
            logger.warning("redis stats read failed (%s)", self._error)
            return None

        refusal_limit = min(MAX_REPLAYED_REFUSALS, self._history_limit)
        registry = MetricsRegistry(
            window_seconds=self._window_seconds,
            history_limit=self._history_limit + refusal_limit,
            stats_source="redis",
        )
        try:
            refusals = await self._client.xrevrange(f"{self._stream}:preauth", count=refusal_limit)
        except Exception as exc:
            # The main stream can still provide fresh decisions, for example
            # during a rolling upgrade of Redis ACLs.
            self._error = f"pre-authentication stream: {type(exc).__name__}"
            refusals = []
        else:
            self._error = ""
        self._last_success = time.time()
        entries = sorted(
            [*entries, *refusals],
            key=lambda entry: _entry_ts_seconds(_as_str(entry[0])),
            reverse=True,
        )
        self._records = len(entries)
        self._skipped = 0

        # Replay oldest→newest so history/last-seen ordering matches real time.
        for entry_id, fields in reversed(entries):
            record = _decode_record(fields)
            if record is None:
                self._skipped += 1
                continue
            await registry.ingest_council_record(
                record, entry_ts=_entry_ts_seconds(_as_str(entry_id))
            )
        return registry


def _as_str(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _decode_record(fields: Any) -> dict[str, Any] | None:
    """Extract the JSON payload from a stream entry's fields ({'data': '<json>'})."""
    if not isinstance(fields, dict):
        return None
    raw = fields.get("data") or fields.get(b"data")
    if raw is None:
        return None
    try:
        record = json.loads(_as_str(raw))
    except (ValueError, TypeError):
        return None
    return record if isinstance(record, dict) else None
