# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Telemetry sinks and bounded async publisher for council stats."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import ssl
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, TypeVar, cast

import httpx
from pydantic import BaseModel

from nomos.auth.signing_executor import drain_signing
from nomos.config.settings import CouncilSettings
from nomos.service.schemas import (
    AuthorizeInput,
    AuthorizeOutput,
    ProposeIntentInput,
    ProposeIntentOutput,
)
from nomos_runtime import (
    ClientTLSConfig,
    require_secure_url,
    strict_transport_profile,
)

if TYPE_CHECKING:
    import redis.asyncio as aioredis

    from nomos.service.council_service import CouncilService

logger = logging.getLogger(__name__)


_TELEMETRY_LABEL_MAX = 96
_DecisionMethod = TypeVar(
    "_DecisionMethod", bound=Callable[..., Awaitable[AuthorizeOutput | ProposeIntentOutput]]
)

# Holds the telemetry record of the request in flight, so the facts of the reply
# (who asked, how the council voted, why it refused) are published with its timing.
DECISION_TELEMETRY_SCOPE: ContextVar[dict[str, Any] | None] = ContextVar(
    "council_telemetry_scope", default=None
)


def decision_telemetry(method: _DecisionMethod) -> _DecisionMethod:
    """Publish one telemetry record per request, completed from its reply."""

    @functools.wraps(method)
    async def wrapper(
        self: CouncilService,
        input_data: AuthorizeInput | ProposeIntentInput,
        *args: Any,
        **kwargs: Any,
    ) -> AuthorizeOutput | ProposeIntentOutput:
        scope: dict[str, Any] = {}
        token = DECISION_TELEMETRY_SCOPE.set(scope)
        result = None
        try:
            result = await method(self, input_data, *args, **kwargs)
            return result
        except Exception:
            try:
                payload = scope.get("payload")
                if payload is None:
                    self._publish_latency(
                        tool=f"council_{method.__name__}",
                        intent_id="",
                        outcome="error",
                        stages={},
                        actors=[],
                        error_class="upstream",
                    )
                else:
                    payload["outcome"] = "error"
                    payload["error_class"] = "upstream"
            except Exception:  # telemetry must never replace the original exception
                logger.debug("council telemetry error record skipped", exc_info=True)
            raise
        finally:
            DECISION_TELEMETRY_SCOPE.reset(token)
            payload = scope.get("payload")
            if payload is not None:
                try:
                    _complete_telemetry(payload, scope, input_data, result)
                except Exception:  # telemetry must never fail a decision
                    logger.debug("council telemetry facts skipped", exc_info=True)
                if self.auth_required and not scope.get("agent_id"):
                    payload["pre_auth_refusal"] = True
                self._telemetry.publish_later(payload)

    # The wrapper forwards the original arguments and returns the method's result unchanged.
    return cast(_DecisionMethod, wrapper)


class _DecisionTelemetry(BaseModel):
    """Decision facts published across the council-to-monitor boundary."""

    risk_level: str
    threshold: str
    approval_votes: int
    denial_votes: int
    abstain_votes: int
    changed_votes: int
    debate_rounds: int
    code_review: str
    missing_permissions: list[str]
    guidance_count: int
    writ_id: str


def _complete_telemetry(
    payload: dict[str, Any],
    scope: dict[str, Any],
    input_data: AuthorizeInput | ProposeIntentInput,
    result: AuthorizeOutput | ProposeIntentOutput | None,
) -> None:
    authenticated = scope.get("agent_id")
    agent_id = authenticated or input_data.agent_id or ""
    payload["agent_id"] = str(agent_id)[:_TELEMETRY_LABEL_MAX]
    payload["agent_authenticated"] = bool(authenticated)
    if result is None:
        return
    # The public wrapper can withhold an approved writ if it expires
    # while the final workflow snapshots are flushed.
    if isinstance(result, AuthorizeOutput) and result.status == "error":
        payload["outcome"] = "error"
    votes = {"approve": 0, "deny": 0, "abstain": 0}
    changed = 0
    for vote in result.council_members:
        decision = vote.decision.lower()
        votes[decision if decision in ("approve", "deny") else "abstain"] += 1
        changed += bool(vote.changed_vote)
    missing = list(getattr(result, "missing_permissions", []))
    payload["decision"] = _DecisionTelemetry(
        risk_level=result.chairman.risk_level if result.chairman else "",
        threshold=result.chairman.threshold if result.chairman else "",
        approval_votes=votes["approve"],
        denial_votes=votes["deny"],
        abstain_votes=votes["abstain"],
        changed_votes=changed,
        debate_rounds=result.debate_rounds,
        code_review=result.code_review.decision.lower() if result.code_review else "",
        missing_permissions=missing,
        guidance_count=len(getattr(result, "guidance", [])),
        writ_id=getattr(result, "writ_id", ""),
    ).model_dump()
    if not payload["error_class"]:
        outcome = payload["outcome"]
        if missing:
            payload["error_class"] = "permission"
        elif outcome == "denied":
            payload["error_class"] = "council"
        elif outcome == "error":
            payload["error_class"] = "upstream"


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
                    await self._post(payload)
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
