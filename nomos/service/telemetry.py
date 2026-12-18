# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Telemetry sinks and bounded async publisher for council stats."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast

import httpx

from nomos.auth.signing_executor import drain_signing
from nomos.config.settings import CouncilSettings
from nomos_runtime import (
    ClientTLSConfig,
    require_secure_url,
    strict_transport_profile,
)

if TYPE_CHECKING:
    import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

# The client category is dashboard metadata and carries no account authority.
request_source: ContextVar[str] = ContextVar("council_request_source", default="direct")


class RedisTelemetrySink:
    """Appends council telemetry records to a capped Redis stream (XADD)."""

    def __init__(self, *, stream: str, maxlen: int, enabled: bool = True):
        self._stream = stream
        self._maxlen = maxlen
        self._enabled = enabled
        self._client: aioredis.Redis | None = None

    def attach(self, client: aioredis.Redis | None) -> None:
        """Wire the council's already-connected redis client (after init_stores)."""
        self._client = client

    @property
    def active(self) -> bool:
        return self._enabled and self._client is not None

    async def publish(self, payload: dict[str, Any]) -> None:
        """XADD the record to the stream. Never raises (best-effort)."""
        if not self.active:
            return
        try:
            # One JSON field keeps nested stages/actors/limiters lossless; the
            # stream entry ID supplies the timestamp, so the record needs no ts.
            await self._client.xadd(  # type: ignore[union-attr]
                self._stream + ":preauth"
                if payload.get("pre_auth_refusal") is True
                else self._stream,
                {"data": json.dumps(payload, separators=(",", ":"))},
                maxlen=self._maxlen,
                approximate=True,
            )
        except Exception as exc:  # stats must never break a decision
            logger.debug("redis telemetry XADD failed: %s", exc)


class CouncilTelemetryPublisher:
    """Independent bounded best-effort HTTP and Redis telemetry lanes."""

    def __init__(self, settings: CouncilSettings):
        cfg = settings.telemetry
        self._enabled = bool(cfg.enabled and cfg.url and cfg.token)
        self._url = cfg.url
        self._token = cfg.token
        self._timeout_seconds = cfg.timeout_ms / 1000
        self._tls = ClientTLSConfig.from_env("COUNCIL_TELEMETRY")
        if self._enabled:
            require_secure_url(
                self._url,
                tls=self._tls,
                label="COUNCIL_TELEMETRY_URL",
                strict=strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE")),
            )
        self._tasks: set[asyncio.Task[None]] = set()
        self._lane_tasks: dict[str, set[asyncio.Task[None]]] = {"http": set(), "redis": set()}
        # Each sink has one independent best-effort admission for a refusal
        # reported before authentication. It cannot fill the decision queue.
        self._refusal_tasks: dict[str, set[asyncio.Task[None]]] = {"http": set(), "redis": set()}
        self._capacity = {"http": cfg.http_capacity, "redis": cfg.redis_capacity}
        self._slots = {
            "http": asyncio.Semaphore(cfg.http_concurrency),
            "redis": asyncio.Semaphore(cfg.redis_concurrency),
        }
        self._http_concurrency = cfg.http_concurrency
        self._dropped = 0
        self._dropped_by_sink = {"http": 0, "redis": 0}
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._http_close_task: asyncio.Task[None] | None = None
        self._http_closed = False
        prefix = settings.redis.key_prefix
        self._redis_sink = RedisTelemetrySink(
            stream=f"{prefix}{cfg.redis_stream}",
            maxlen=cfg.redis_maxlen,
            enabled=bool(cfg.redis_enabled),
        )

    def attach_redis(self, client: Any) -> None:
        """Borrow the service Redis client; the publisher never closes it."""
        self._redis_sink.attach(client)

    @property
    def dropped_by_sink(self) -> dict[str, int]:
        """Admission drops; shutdown cancellations are reported separately."""
        return dict(self._dropped_by_sink)

    def publish_later(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("telemetry publish skipped: no running event loop")
            return
        for name, enabled in (("redis", self._redis_sink.active), ("http", self._enabled)):
            if not enabled:
                continue
            refusal = payload.get("pre_auth_refusal") is True
            tasks = self._refusal_tasks[name] if refusal else self._lane_tasks[name]
            if len(tasks) >= (1 if refusal else self._capacity[name]):
                self._dropped += 1
                self._dropped_by_sink[name] += 1
                count = self._dropped_by_sink[name]
                if count == 1 or count % 1000 == 0:
                    logger.warning("telemetry %s lane dropped %d record(s)", name, count)
                continue
            task = loop.create_task(self._deliver(name, payload))
            self._tasks.add(task)
            tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(tasks.discard)

    async def _deliver(self, name: str, payload: dict[str, Any]) -> None:
        try:
            async with self._slots[name]:
                if name == "redis":
                    await self._redis_sink.publish(payload)
                else:
                    # Dashboard attribution belongs to the Redis reader. Keep the HTTP
                    # timing contract for collectors configured before that was added.
                    await self._post(
                        {
                            key: value
                            for key, value in payload.items()
                            if key
                            not in {"dashboard", "agent_id", "agent_authenticated", "decision"}
                        }
                    )
        except Exception as exc:
            logger.debug("telemetry %s delivery failed: %s", name, type(exc).__name__)

    async def _post(self, payload: dict[str, Any]) -> None:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                # COUNCIL_TELEMETRY_TLS_*: that CA and client certificate when
                # set, the default trust store otherwise.
                verify=self._tls.ssl_context()
                if self._tls.enabled
                else ssl.create_default_context(),
                trust_env=True,
                follow_redirects=False,
                timeout=httpx.Timeout(self._timeout_seconds),
                limits=httpx.Limits(
                    max_connections=self._http_concurrency,
                    max_keepalive_connections=self._http_concurrency,
                ),
            )
        response = await self._http_client.post(
            self._url,
            content=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Council-Internal-Token": self._token},
        )
        # Telemetry redirects fail closed: a credential-bearing POST is never
        # replayed against a redirected endpoint.
        if response.status_code >= 300:
            raise RuntimeError(f"Telemetry returned HTTP {response.status_code}")

    async def aclose(self, timeout_s: float = 5.0) -> None:
        """Stop admission; bound best-effort draining without touching shared Redis."""
        if self._close_task is None or (
            self._close_task.done()
            and (
                self._close_task.cancelled()
                or self._close_task.exception() is not None
                or (self._http_client is not None and not self._http_closed)
            )
        ):
            self._closed = True
            self._close_task = asyncio.create_task(self._close(timeout_s))
        await drain_signing(self._close_task)

    async def _close(self, timeout_s: float) -> None:
        tasks = tuple(self._tasks)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout_s)
            if pending:
                logger.warning("telemetry shutdown dropped %d pending record(s)", len(pending))
                for task in pending:
                    task.cancel()
                _, surviving = await asyncio.wait(pending, timeout=min(timeout_s, 0.1))
                if surviving:
                    logger.warning(
                        "telemetry shutdown left %d cancellation-resistant task(s)", len(surviving)
                    )
        self._redis_sink.attach(None)
        if self._http_client is not None and not self._http_closed:

            async def close_http() -> None:
                await cast(httpx.AsyncClient, self._http_client).aclose()
                self._http_closed = True

            if self._http_close_task is None or (
                self._http_close_task.done()
                and (
                    self._http_close_task.cancelled()
                    or self._http_close_task.exception() is not None
                )
            ):
                self._http_close_task = asyncio.create_task(close_http())
            closing = self._http_close_task
            _, pending = await asyncio.wait({closing}, timeout=min(timeout_s, 0.1))
            if pending:
                # Close is still owned by its task, even if a custom transport
                # resists cancellation. Do not indefinitely hold service teardown.
                logger.warning("telemetry HTTP transport close exceeded shutdown budget")
                closing.add_done_callback(self._consume_close_error)
                raise RuntimeError("Telemetry HTTP transport close is still pending")
            self._consume_close_error(closing)
            # Record delivery is best-effort; leaking an owned transport is a
            # lifecycle failure. Propagate it so service/registry retain retry.
            closing.result()

    @staticmethod
    def _consume_close_error(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("telemetry HTTP transport close failed")
