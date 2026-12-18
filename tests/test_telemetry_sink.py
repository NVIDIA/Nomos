# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Redis telemetry sink (nomos/service/telemetry.py) and the
publisher fan-out (council writes stats to the Redis stream post-gateway)."""

import asyncio
import json

import httpx
import pytest

from nomos.service.telemetry import RedisTelemetrySink


class FakeRedis:
    """Minimal async stand-in capturing xadd calls."""

    def __init__(self, *, fail: bool = False):
        self.calls: list[dict] = []
        self._fail = fail

    async def xadd(self, stream, fields, *, maxlen=None, approximate=None):
        if self._fail:
            raise ConnectionError("redis down")
        self.calls.append(
            {"stream": stream, "fields": fields, "maxlen": maxlen, "approximate": approximate}
        )
        return b"1-0"


PAYLOAD = {
    "tool": "council_propose_intent",
    "council_id": "council-prod",
    "intent_id": "abc123",
    "outcome": "approved",
    "stages": {"total": 1234.5, "opa": 12.0},
    "actors": [{"role": "member", "member_id": "m1", "duration_ms": 800.0}],
    "limiters": [],
}


@pytest.mark.asyncio
async def test_sink_inactive_without_client_is_noop():
    sink = RedisTelemetrySink(stream="nomos:council:telemetry", maxlen=5000)
    assert sink.active is False
    await sink.publish(PAYLOAD)  # must not raise


@pytest.mark.asyncio
async def test_sink_xadds_payload_with_cap():
    sink = RedisTelemetrySink(stream="nomos:council:telemetry", maxlen=5000)
    client = FakeRedis()
    sink.attach(client)
    assert sink.active is True

    await sink.publish(PAYLOAD)

    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["stream"] == "nomos:council:telemetry"
    assert call["maxlen"] == 5000 and call["approximate"] is True
    # Payload is stored losslessly as one JSON field; ts comes from the entry ID.
    assert json.loads(call["fields"]["data"]) == PAYLOAD


@pytest.mark.asyncio
async def test_pre_auth_refusals_do_not_consume_decision_admission_or_retention(monkeypatch):
    from nomos.config.settings import CouncilSettings
    from nomos.service.telemetry import CouncilTelemetryPublisher

    publisher = CouncilTelemetryPublisher(
        CouncilSettings(
            telemetry={
                "enabled": True,
                "url": "http://unused",
                "token": "test",
                "http_capacity": 1,
                "redis_capacity": 1,
                "http_concurrency": 1,
                "redis_concurrency": 1,
            }
        )
    )
    client = FakeRedis()
    publisher.attach_redis(client)
    posted = []

    async def record(payload):
        posted.append(payload)

    monkeypatch.setattr(publisher, "_post", record)
    refused = {**PAYLOAD, "intent_id": "", "error_class": "auth", "pre_auth_refusal": True}
    publisher.publish_later(refused)
    publisher.publish_later(refused)
    publisher.publish_later(PAYLOAD)
    await publisher.aclose()
    assert publisher.dropped_by_sink == {"http": 1, "redis": 1}
    assert posted == [refused, PAYLOAD]
    assert len(client.calls) == 2
    refusal, decision = client.calls
    assert refusal["stream"] == decision["stream"] + ":preauth"
    assert json.loads(decision["fields"]["data"]) == PAYLOAD


@pytest.mark.asyncio
async def test_sink_swallows_redis_errors():
    sink = RedisTelemetrySink(stream="s", maxlen=100)
    sink.attach(FakeRedis(fail=True))
    await sink.publish(PAYLOAD)  # best-effort: must not raise


@pytest.mark.asyncio
async def test_disabled_sink_does_not_publish():
    sink = RedisTelemetrySink(stream="s", maxlen=100, enabled=False)
    client = FakeRedis()
    sink.attach(client)
    assert sink.active is False
    await sink.publish(PAYLOAD)
    assert client.calls == []


@pytest.mark.asyncio
async def test_publisher_fans_out_to_redis_when_http_disabled():
    """publish_later fires the redis sink even when the HTTP sink is off."""
    from nomos.config.settings import CouncilSettings
    from nomos.service.telemetry import CouncilTelemetryPublisher

    settings = CouncilSettings()  # telemetry.enabled defaults False (no HTTP)
    pub = CouncilTelemetryPublisher(settings)
    client = FakeRedis()
    pub.attach_redis(client)

    pub.publish_later(PAYLOAD)
    # publish_later schedules an asyncio task; let it run.
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    for t in pending:
        await t

    assert len(client.calls) == 1
    assert client.calls[0]["stream"].endswith("council:telemetry")


@pytest.mark.asyncio
async def test_publisher_keeps_dashboard_attribution_on_the_redis_lane():
    from nomos.config.settings import CouncilSettings
    from nomos.service.telemetry import CouncilTelemetryPublisher

    publisher = CouncilTelemetryPublisher(
        CouncilSettings(
            telemetry={"enabled": True, "url": "https://monitor.invalid/records", "token": "test"}
        )
    )
    redis = FakeRedis()
    publisher.attach_redis(redis)
    http_payloads = []

    def record_request(request):
        http_payloads.append(json.loads(request.content))
        return httpx.Response(200)

    publisher._http_client = httpx.AsyncClient(transport=httpx.MockTransport(record_request))
    enriched = {
        **PAYLOAD,
        "agent_id": "agent-a",
        "agent_authenticated": True,
        "decision": {"approval_votes": 2, "missing_permissions": ["example"]},
        "dashboard": {"agent_id": "agent-a", "source": "grpc", "approval_votes": 2},
    }

    publisher.publish_later(enriched)
    await publisher.aclose()

    assert http_payloads == [PAYLOAD]
    assert [json.loads(call["fields"]["data"]) for call in redis.calls] == [enriched]
    assert enriched["dashboard"]["agent_id"] == "agent-a"


@pytest.mark.asyncio
async def test_publisher_drops_records_when_the_sink_is_behind():
    import asyncio

    from nomos.config.settings import CouncilSettings
    from nomos.service.telemetry import CouncilTelemetryPublisher

    publisher = CouncilTelemetryPublisher(
        CouncilSettings(
            telemetry={
                "enabled": True,
                "url": "http://unused",
                "token": "test",
                "redis_enabled": False,
                "http_capacity": 64,
            }
        )
    )
    release = asyncio.Event()
    published: list[dict] = []

    async def stuck(payload):
        await release.wait()
        published.append(payload)

    publisher._post = stuck
    for i in range(89):
        publisher.publish_later({"i": i})
    assert len(publisher._tasks) == 64
    assert publisher.dropped_by_sink == {"http": 25, "redis": 0}
    release.set()
    await asyncio.gather(*list(publisher._tasks))
    assert len(published) == 64
    publisher.publish_later({"i": "after"})
    assert publisher.dropped_by_sink["http"] == 25
    await publisher.aclose()
