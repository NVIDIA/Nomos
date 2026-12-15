# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""End-to-end tests for the monitor FastAPI app via in-process ASGI.

Validates that the proxy path, dashboard endpoints, and health probe wire
into the metrics registry correctly.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from monitor.server.redis_stats import RedisStatsReader
from nomos_runtime import DeploymentPreflightError


@pytest.fixture
def upstream_app() -> FastAPI:
    """Tiny upstream that mimics MCP's POST /mcp shape."""
    app = FastAPI()

    @app.post("/mcp")
    async def mcp(request: Request):
        body = await request.body()
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {}
        return JSONResponse({"echo": parsed}, status_code=200)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    return app


@pytest.fixture
def monitor_app(upstream_app, monkeypatch):
    """Build a monitor FastAPI app whose upstream client targets `upstream_app`."""
    from monitor.server.main import build_app

    monkeypatch.setenv("MONITOR_INTERNAL_TOKEN", "test-monitor-token")
    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    upstream_transport = httpx.ASGITransport(app=upstream_app)
    return build_app(
        upstream_url="http://upstream/mcp",
        upstream_health_url="http://upstream/healthz",
        upstream_transport=upstream_transport,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "username", "has_password", "mode", "expected"),
    [
        ("redis", "", True, "standalone", "unavailable"),
        ("redis", "default", True, "standalone", "unavailable"),
        ("redis", "nomos-monitor", False, "standalone", "unavailable"),
        ("redis", "nomos-monitor", True, "sentinel", "unavailable"),
        ("redis", "nomos-monitor", True, "standalone", "redis"),
        ("inline", "", False, "sentinel", "inline"),
    ],
)
async def test_monitor_selects_configured_telemetry_at_startup(
    monkeypatch, source, username, has_password, mode, expected
):
    from monitor.server.main import build_app
    from nomos_runtime import redis_client

    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "dev")
    monkeypatch.setenv("MONITOR_STATS_SOURCE", source)
    monkeypatch.setenv("MONITOR_REDIS_USERNAME", username)
    reader_password = "fixture-redis-reader"  # pragma: allowlist secret
    monkeypatch.setenv("MONITOR_REDIS_PASSWORD", reader_password if has_password else "")
    monkeypatch.setenv("MONITOR_REDIS_MODE", mode)
    monkeypatch.delenv("MONITOR_REDIS_SENTINEL_SERVICE_NAME", raising=False)
    monkeypatch.setenv("MONITOR_REDIS_TLS_ENABLED", "false")
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "files")
    monkeypatch.setenv("MONITOR_LEDGER_PATHS", "")
    monkeypatch.setenv("MONITOR_UPSTREAM_TLS_ENABLED", "false")
    dashboard_password = "fixture-dashboard-value"  # pragma: allowlist secret
    monkeypatch.setenv("MONITOR_DASHBOARD_USER", "admin")
    monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", dashboard_password)

    redis = AsyncMock()
    redis.xrevrange.return_value = []
    if expected == "redis":
        monkeypatch.setattr(redis_client, "create_redis_client", lambda config: redis)

    app = build_app(upstream_url="http://upstream/mcp")
    if source == "redis":
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://monitor"
        ) as browser:
            assert (await browser.get("/api/recent")).status_code == 401
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://monitor",
        auth=("admin", dashboard_password),
    ) as browser:
        metrics = await browser.get("/api/metrics")
        recent = await browser.get("/api/recent")
        export = await browser.get("/api/export.csv")
        if expected == "unavailable":
            for result in (metrics, recent, export):
                assert result.status_code == 503
                assert result.json() == {"error": "stats_unavailable"}
        else:
            assert metrics.status_code == recent.status_code == export.status_code == 200
            assert metrics.json()["stats_source"] == expected
            assert metrics.json()["completed_in_window"] == 0
            assert recent.json() == {"rows": []}
        for path in ("/", "/livez", "/api/ledger"):
            assert (await browser.get(path)).status_code == 200
    await app.state.upstream.aclose()


@pytest.mark.asyncio
async def test_monitor_reports_unavailable_redis_telemetry(monitor_app):
    redis = AsyncMock()
    redis.xrevrange.side_effect = ConnectionError("Redis fixture is offline")
    monitor_app.state.stats_reader = RedisStatsReader(redis, stream="test:telemetry")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=monitor_app), base_url="http://monitor"
    ) as browser:
        for path in ("/api/metrics", "/api/recent", "/api/export.csv"):
            result = await browser.get(path)
            assert result.status_code == 503
            assert result.json() == {"error": "stats_unavailable"}
        assert (await browser.get("/livez")).status_code == 200
    redis.xrevrange.assert_awaited_once()


def _ledger_entry(sequence: int, payload: dict, previous_hash: str | None) -> dict:
    timestamp = f"2026-05-01T12:00:0{sequence}+00:00"
    content = {
        "sequence": sequence,
        "entry_type": "intent_submitted" if sequence else "policy_updated",
        "payload": payload,
        "timestamp": timestamp,
        "previous_hash": previous_hash,
    }
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        **content,
        "content_hash": f"sha256:{digest}",
        "signatures": [{"signer_id": "council-key", "signature_hex": "abc"}],
        "metadata": {},
    }


def _basic_auth(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def test_monitor_dev_profile_allows_blank_dashboard_password(upstream_app, monkeypatch):
    from monitor.server.main import build_app

    monkeypatch.delenv("NOMOS_DEPLOY_PROFILE", raising=False)
    monkeypatch.setenv("MONITOR_INTERNAL_TOKEN", "test-monitor-token")
    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)

    app = build_app(
        upstream_url="http://upstream/mcp",
        upstream_health_url="http://upstream/healthz",
        upstream_transport=httpx.ASGITransport(app=upstream_app),
    )

    assert app.state.dashboard_password == ""


@pytest.mark.parametrize("password", [None, " ", "admin"])
@pytest.mark.parametrize("source", ["redis", "inline"])
def test_monitor_requires_a_nondefault_dashboard_password(monkeypatch, password, source):
    from monitor.server.main import build_app

    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "dev")
    monkeypatch.setenv("MONITOR_STATS_SOURCE", f" {source.upper()} ")
    if source == "inline":
        monkeypatch.setenv("MONITOR_REQUIRE_DASHBOARD_PASSWORD", "true")
    else:
        monkeypatch.delenv("MONITOR_REQUIRE_DASHBOARD_PASSWORD", raising=False)
    if password is None:
        monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", password)

    with pytest.raises(ValueError, match="MONITOR_DASHBOARD_PASSWORD"):
        build_app()


def test_monitor_inline_starts_with_a_configured_dashboard_password(monkeypatch):
    from monitor.server.main import build_app

    dashboard_password = "fixture-dashboard-value"  # pragma: allowlist secret
    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "dev")
    monkeypatch.setenv("MONITOR_STATS_SOURCE", "inline")
    monkeypatch.setenv("MONITOR_REQUIRE_DASHBOARD_PASSWORD", "true")
    monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", dashboard_password)

    assert build_app().state.dashboard_password == dashboard_password


def test_monitor_alpha_profile_rejects_blank_dashboard_password(upstream_app, monkeypatch):
    from monitor.server.main import build_app

    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
    monkeypatch.setenv("MONITOR_INTERNAL_TOKEN", "generated-monitor-token")
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "generated-proxy-token")
    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)

    with pytest.raises(DeploymentPreflightError) as exc:
        build_app(
            upstream_url="http://upstream/mcp",
            upstream_health_url="http://upstream/healthz",
            upstream_transport=httpx.ASGITransport(app=upstream_app),
        )

    assert exc.value.issues == ("MONITOR_DASHBOARD_PASSWORD is required",)


def test_monitor_alpha_profile_rejects_default_internal_token(upstream_app, monkeypatch):
    from monitor.server.main import build_app

    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
    monkeypatch.setenv("MONITOR_INTERNAL_TOKEN", "nomos-dev-telemetry")
    monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", "generated-dashboard-password")
    monkeypatch.setenv("MONITOR_MCP_PROXY_TOKEN", "generated-proxy-token")

    with pytest.raises(DeploymentPreflightError) as exc:
        build_app(
            upstream_url="http://upstream/mcp",
            upstream_health_url="http://upstream/healthz",
            upstream_transport=httpx.ASGITransport(app=upstream_app),
        )

    assert exc.value.issues == ("MONITOR_INTERNAL_TOKEN uses a known development default",)


def test_monitor_redis_strict_profile_requires_hostname_verification(monkeypatch, tmp_path):
    from monitor.server.main import _build_stats_reader

    ca_file = tmp_path / "ca.crt"
    cert_file = tmp_path / "client.crt"
    key_file = tmp_path / "client.key"
    for path in (ca_file, cert_file, key_file):
        path.write_text("test")
    monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "production")
    monkeypatch.setenv("MONITOR_STATS_SOURCE", "redis")
    monkeypatch.setenv("MONITOR_REDIS_TLS_ENABLED", "true")
    monkeypatch.setenv("MONITOR_REDIS_TLS_CA_FILE", str(ca_file))
    monkeypatch.setenv("MONITOR_REDIS_TLS_CERT_FILE", str(cert_file))
    monkeypatch.setenv("MONITOR_REDIS_TLS_KEY_FILE", str(key_file))
    monkeypatch.setenv("MONITOR_REDIS_TLS_VERIFY_HOSTNAME", "false")

    with pytest.raises(ValueError, match="mTLS with hostname verification"):
        _build_stats_reader(60.0, 100)


@pytest.mark.asyncio
async def test_monitor_does_not_serve_mcp(monitor_app):
    transport = httpx.ASGITransport(app=monitor_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        response = await client.post("/mcp", json={"jsonrpc": "2.0", "method": "initialize"})
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_metrics_and_recent_report_council_telemetry(monitor_app):
    import time

    registry = monitor_app.state.metrics
    await registry.ingest_council_record(
        {"tool": "council_authorize", "outcome": "approved", "stages": {"total": 120}},
        entry_ts=time.time(),
    )
    transport = httpx.ASGITransport(app=monitor_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        metrics = (await client.get("/api/metrics")).json()
        recent = (await client.get("/api/recent")).json()["rows"]

    assert metrics["completed_in_window"] == 1
    assert metrics["by_tool"] == {"council_authorize": 1}
    assert recent[0]["tool"] == "council_authorize"
    assert recent[0]["source"] == "council"


@pytest.mark.asyncio
async def test_healthz_reports_self_and_upstream(monitor_app):
    transport = httpx.ASGITransport(app=monitor_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        resp = await client.get("/healthz")
    assert resp.status_code == 200
    data = resp.json()
    assert data["monitor"]["ok"] is True
    assert data["upstream"]["ok"] is True


@pytest.mark.asyncio
async def test_debug_tools_list_proxies_upstream_health(monitor_app):
    transport = httpx.ASGITransport(app=monitor_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        resp = await client.get("/debug/tools/list")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


@pytest.mark.asyncio
async def test_root_serves_dashboard_html(monitor_app):
    transport = httpx.ASGITransport(app=monitor_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        resp = await client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert b"Council Monitor" in resp.content


@pytest.mark.asyncio
async def test_dashboard_auth_protects_board_api_and_static(upstream_app, monkeypatch):
    from monitor.server.main import build_app

    monkeypatch.setenv("MONITOR_DASHBOARD_USER", "ops")
    monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", "board-pass")  # pragma: allowlist secret
    upstream_transport = httpx.ASGITransport(app=upstream_app)
    app = build_app(
        upstream_url="http://upstream/mcp",
        upstream_health_url="http://upstream/healthz",
        upstream_transport=upstream_transport,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        root = await client.get("/")
        api = await client.get("/api/config")
        static = await client.get("/static/app.js")
        bad = await client.get("/api/config", headers=_basic_auth("ops", "wrong"))
        good = await client.get("/api/config", headers=_basic_auth("ops", "board-pass"))

    assert root.status_code == 401
    assert root.headers["www-authenticate"].startswith("Basic ")
    assert api.status_code == 401
    assert static.status_code == 401
    assert bad.status_code == 401
    assert good.status_code == 200
    assert good.json()["upstream_url"] == "http://upstream/mcp"


@pytest.mark.asyncio
async def test_dashboard_auth_preserves_health_and_internal_telemetry(upstream_app, monkeypatch):
    from monitor.server.main import build_app

    monkeypatch.setenv("MONITOR_INTERNAL_TOKEN", "test-monitor-token")
    monkeypatch.setenv("MONITOR_DASHBOARD_PASSWORD", "board-pass")  # pragma: allowlist secret
    upstream_transport = httpx.ASGITransport(app=upstream_app)
    app = build_app(
        upstream_url="http://upstream/mcp",
        upstream_health_url="http://upstream/healthz",
        upstream_transport=upstream_transport,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        health = await client.get("/healthz")
        debug = await client.get("/debug/tools/list")
        internal = await client.post(
            "/internal/council-latency",
            json={"tool": "council_authorize"},
            headers={"X-Council-Internal-Token": "test-monitor-token"},
        )

    assert health.status_code == 200
    assert debug.status_code == 200
    assert internal.status_code == 200


@pytest.mark.asyncio
async def test_internal_council_latency_requires_token(monitor_app):
    transport = httpx.ASGITransport(app=monitor_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        resp = await client.post("/internal/council-latency", json={"tool": "council_authorize"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_internal_council_latency_updates_metrics(monitor_app):
    transport = httpx.ASGITransport(app=monitor_app)
    telemetry = {
        "tool": "council_authorize",
        "intent_id": "intent-test",
        "outcome": "approved",
        "stages": {"chairman": 1200.0, "review_collect": 2400.0, "total": 3700.0},
        "actors": [
            {
                "role": "chairman",
                "member_id": "chairman",
                "provider": "nv_inference",
                "duration_ms": 1200.0,
                "decision": "unanimous",
            },
            {
                "role": "council_member",
                "member_id": "command-integrity",
                "provider": "nv_inference",
                "duration_ms": 2400.0,
                "decision": "approve",
            },
        ],
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        resp = await client.post(
            "/internal/council-latency",
            json=telemetry,
            headers={"X-Council-Internal-Token": "test-monitor-token"},
        )
        metrics = await client.get("/api/metrics")
    assert resp.status_code == 200
    data = metrics.json()
    assert data["council_stage_latency"]["chairman"]["count"] == 1
    assert data["council_stage_latency"]["chairman"]["p95_ms"] == 1200.0
    assert data["council_actor_latency"]["chairman:chairman"]["last_decision"] == "unanimous"
    member = data["council_actor_latency"]["council_member:command-integrity"]
    assert member["p95_ms"] == 2400.0
    assert member["provider"] == "nv_inference"


@pytest.mark.asyncio
async def test_export_csv_includes_long_term_totals_and_latency(monitor_app):
    transport = httpx.ASGITransport(app=monitor_app)
    telemetry = {
        "tool": "council_authorize",
        "stages": {"chairman": 1200.0},
        "actors": [
            {
                "role": "chairman",
                "member_id": "chairman",
                "provider": "nv_inference",
                "duration_ms": 1200.0,
                "decision": "unanimous",
            }
        ],
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        import time

        await monitor_app.state.metrics.ingest_council_record(
            {"tool": "council_authorize", "outcome": "approved"},
            entry_ts=time.time(),
        )
        await client.post(
            "/internal/council-latency",
            json=telemetry,
            headers={"X-Council-Internal-Token": "test-monitor-token"},
        )
        resp = await client.get("/api/export.csv")

    assert resp.status_code == 200
    assert "text/csv" in resp.headers["content-type"]
    assert "attachment" in resp.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert {
        "section": "summary",
        "name": "monitor",
        "metric": "completed_total",
        "value": "1",
    } in rows
    assert {
        "section": "source_total",
        "name": "council",
        "metric": "count",
        "value": "1",
    } in rows
    assert {
        "section": "stage_latency",
        "name": "chairman",
        "metric": "p95_ms",
        "value": "1200.0",
    } in rows


@pytest.mark.asyncio
async def test_ledger_api_lists_chains_and_entries(upstream_app, monkeypatch, tmp_path):
    from monitor.server.main import build_app

    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    ledger = tmp_path / "council-ledger.jsonl"
    genesis = _ledger_entry(
        0,
        {"chain_id": "ledger-council-test", "creator_id": "test"},
        None,
    )
    submitted = _ledger_entry(
        1,
        {"intent_id": "intent-1", "agent_id": "agent-test", "auth_token": "secret"},
        genesis["content_hash"],
    )
    ledger.write_text(json.dumps(genesis) + "\n" + json.dumps(submitted) + "\n")
    monkeypatch.setenv("MONITOR_LEDGER_PATHS", str(ledger))
    upstream_transport = httpx.ASGITransport(app=upstream_app)
    app = build_app(
        upstream_url="http://upstream/mcp",
        upstream_health_url="http://upstream/healthz",
        upstream_transport=upstream_transport,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        listing = await client.get("/api/ledger")
        detail = await client.get("/api/ledger/ledger-council-test/1")

    assert listing.status_code == 200
    payload = listing.json()
    assert payload["summary"]["entry_count"] == 2
    assert payload["chains"][0]["is_valid"] is True
    assert payload["entries"][0]["sequence"] == 1
    assert detail.status_code == 200
    assert detail.json()["payload"]["auth_token"] == "[redacted]"


@pytest.mark.asyncio
async def test_dashboard_reports_decision_metrics_from_council_telemetry(monitor_app):
    import time

    await monitor_app.state.metrics.ingest_council_record(
        {
            "tool": "council_authorize",
            "outcome": "approved",
            "stages": {"total": 120},
            "dashboard": {
                "agent_id": "agent-demo",
                "source": "demo",
                "risk_level": "low",
                "threshold": "unanimous",
                "approval_votes": 2,
            },
        },
        entry_ts=time.time(),
    )

    transport = httpx.ASGITransport(app=monitor_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        metrics = (await client.get("/api/metrics")).json()
        recent = (await client.get("/api/recent")).json()["rows"]

    assert metrics["decisions_total"] == 1
    assert metrics["by_decision_outcome"] == {"approved": 1}
    assert metrics["by_risk"] == {"low": 1}
    assert recent[0]["source"] == "demo"
    assert recent[0]["request"]["agent_id"] == "agent-demo"
    assert recent[0]["decision"]["approval_votes"] == 2
