# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""End-to-end tests for the monitor FastAPI app via in-process ASGI.

Validates that the proxy path, dashboard endpoints, and health probe wire
into the metrics registry correctly.
"""

from __future__ import annotations

import asyncio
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
async def test_http_receipt_counts_council_error_without_inferring_transport(monitor_app):
    transport = httpx.ASGITransport(app=monitor_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        response = await client.post(
            "/internal/council-latency",
            headers={"X-Council-Internal-Token": "test-monitor-token"},
            json={
                "tool": "council_authorize",
                "council_id": "council-a",
                "intent_id": "intent-1",
                "outcome": "error",
                "stages": {"total": 1200},
            },
        )
        assert response.json() == {"ok": True}
        data = (await client.get("/api/metrics?council_id=council-a")).json()
        rows = (await client.get("/api/recent")).json()["rows"]
    assert data["completed_total"] == data["error_total"] == 1
    assert data["error_count"] == data["council_error_count"] == 1
    assert data["transport_error_count"] is None
    assert data["council_stage_latency"]["total"]["count"] == 1
    assert len(rows) == 1
    assert rows[0]["decision"]["outcome"] == "error"
    assert rows[0]["status_code"] is None


@pytest.mark.asyncio
async def test_export_csv_matches_selected_council(monitor_app):
    import time

    for council in ("a", "a", "b"):
        await monitor_app.state.metrics.ingest_council_record(
            {"tool": "council_authorize", "council_id": council, "outcome": "approved"},
            entry_ts=time.time(),
        )
    transport = httpx.ASGITransport(app=monitor_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        for council, count in (("a", 2), ("b", 1), ("missing", 0), ("", 3)):
            params = {"council_id": council}
            metrics = (await client.get("/api/metrics", params=params)).json()
            response = await client.get("/api/export.csv", params=params)
            rows = csv.DictReader(io.StringIO(response.text))
            total = next(row["value"] for row in rows if row["metric"] == "completed_total")
            assert int(total) == metrics["completed_total"] == count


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


@pytest.fixture
def api_ledger_client(monkeypatch):
    from monitor.server.main import build_app

    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)

    def build(handler):
        app = build_app(
            upstream_url="http://upstream/mcp",
            upstream_transport=httpx.MockTransport(handler),
        )
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://monitor")

    return build


def _api_ledger_response(entries, args):
    head = len(entries) - 1
    cursor = args["cursor"] if args["cursor"] is not None else head
    start = min(cursor, head)
    page = entries[max(0, start - args["limit"] + 1) : start + 1][::-1]
    return httpx.Response(
        200, json={"chain_id": "ledger-test", "head_sequence": head, "entries": page}
    )


@pytest.mark.asyncio
async def test_api_ledger_verification_refuses_overlap_without_blocking_reads(api_ledger_client):
    genesis = _ledger_entry(0, {"chain_id": "ledger-test"}, None)
    started = asyncio.Event()
    resume = asyncio.Event()
    calls = []

    async def upstream(request):
        args = json.loads(request.content)
        calls.append(args)
        if len(calls) == 1:
            started.set()
            await resume.wait()
        return _api_ledger_response([genesis], args)

    async with api_ledger_client(upstream) as client:
        first = asyncio.create_task(client.get("/api/ledger", params={"validate": "true"}))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            busy = await client.get("/api/ledger", params={"validate": "true"})
            assert busy.status_code == 503
            assert busy.headers["Retry-After"] == "1"
            assert "already in progress" in busy.json()["detail"]
            assert len(calls) == 1
            listing = await client.get("/api/ledger")
            assert listing.status_code == 200
            assert listing.json()["validation_mode"] == "fast"
            detail = await client.get("/api/ledger/ledger-test/0")
            assert detail.status_code == 200
        finally:
            resume.set()
            finished = await first
        assert finished.json()["validation_mode"] == "full"
        next_verification = await client.get("/api/ledger", params={"validate": "true"})
        assert next_verification.json()["validation_mode"] == "full"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["deadline", "entry-cap"])
async def test_api_ledger_verification_retains_partial_results(
    api_ledger_client, monkeypatch, stop
):
    from monitor.server import ledger_api

    monkeypatch.setattr(ledger_api, "COUNCIL_PAGE_LIMIT", 2)
    if stop == "deadline":
        monkeypatch.setattr(ledger_api, "MAX_VALIDATION_SECONDS", 0.2)
    else:
        monkeypatch.setattr(ledger_api, "MAX_VALIDATED_ENTRIES", 3)
    entries = []
    for sequence in range(5):
        previous = entries[-1]["content_hash"] if entries else None
        entries.append(_ledger_entry(sequence, {"chain_id": "ledger-test"}, previous))
    calls = []

    async def upstream(request):
        args = json.loads(request.content)
        calls.append(args)
        if stop == "deadline" and args["cursor"] == 2:
            await asyncio.Event().wait()
        return _api_ledger_response(entries, args)

    async with api_ledger_client(upstream) as client:
        response = await asyncio.wait_for(
            client.get("/api/ledger", params={"validate": "true", "limit": 1}), timeout=2
        )

    assert response.status_code == 200
    assert calls[-1] == {"cursor": 2, "limit": 2 if stop == "deadline" else 1}
    data = response.json()
    assert data["validation_mode"] == "partial"
    assert data["chains"][0]["fully_validated"] is False
    assert data["summary"]["validated_entry_count"] == (2 if stop == "deadline" else 3)
    assert data["summary"]["signed_entry_count"] is None
    assert data["summary"]["signatures_verified"] is False
    assert data["entries"][0]["sequence"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("timed_out_call", [2, 3])
async def test_api_ledger_verification_keeps_broken_head_on_timeout(
    api_ledger_client, timed_out_call
):
    head = _ledger_entry(0, {"chain_id": "ledger-test"}, None)
    head["payload"]["changed"] = True
    calls = 0

    async def upstream(request):
        nonlocal calls
        calls += 1
        if calls == timed_out_call:
            raise httpx.ReadTimeout("ledger read timed out", request=request)
        return _api_ledger_response([head], json.loads(request.content))

    async with api_ledger_client(upstream) as client:
        response = await client.get("/api/ledger", params={"validate": "true"})

    data = response.json()
    assert data["validation_mode"] == "partial"
    assert data["summary"]["invalid_chain_count"] == 1
    assert data["summary"]["validated_entry_count"] == 1
    assert data["chains"][0]["broken_at"] == 0
    assert data["chains"][0]["fully_validated"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "validated"),
    [
        ("head-hash", 1),
        ("display-chain", 1),
        ("later-chain", 2),
        ("later-council", 2),
        ("later-unknown-council", 2),
        ("append", 5),
    ],
)
async def test_api_ledger_verification_stays_on_the_initial_snapshot(
    api_ledger_client, monkeypatch, change, validated
):
    from monitor.server import ledger_api

    monkeypatch.setattr(ledger_api, "COUNCIL_PAGE_LIMIT", 2)
    entries = []
    for sequence in range(5):
        previous = entries[-1]["content_hash"] if entries else None
        entries.append(_ledger_entry(sequence, {"intent_id": f"i-{sequence}"}, previous))
    appended = _ledger_entry(5, {"intent_id": "new"}, entries[-1]["content_hash"])
    calls = []

    async def upstream(request):
        args = json.loads(request.content)
        calls.append(args)
        call = len(calls)
        history = [*entries, appended] if change == "append" and call > 1 else entries
        if change == "head-hash" and call == 3:
            replacement = _ledger_entry(4, {"intent_id": "other"}, entries[3]["content_hash"])
            history = [*entries[:4], replacement]
        body = _api_ledger_response(history, args).json()
        body["council_id"] = "council-initial"
        if (change == "display-chain" and call == 2) or (change == "later-chain" and call == 4):
            body["chain_id"] = "ledger-other"
        if (change == "later-council") and call == 4:
            body["council_id"] = "council-other"
        if (change == "later-unknown-council") and call == 4:
            del body["council_id"]
        return httpx.Response(200, json=body)

    async with api_ledger_client(upstream) as client:
        response = await client.get("/api/ledger", params={"validate": "true", "limit": 1})

    data = response.json()
    complete = change == "append"
    assert data["validation_mode"] == ("full" if complete else "partial")
    assert data["summary"]["validated_entry_count"] == validated
    assert data["summary"]["invalid_chain_count"] == 0
    assert data["chains"][0]["head_hash"] == entries[-1]["content_hash"]
    assert data["chains"][0]["fully_validated"] is complete
    assert data["chains"][0]["broken_at"] is None
    assert calls[0].get("council_id") is None
    assert all(call.get("council_id") == "council-initial" for call in calls[1:])
    if change == "display-chain":
        assert data["entries"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [False, True])
async def test_only_operator_approved_ledger_scopes_are_forwarded(
    api_ledger_client, monkeypatch, allowed
):
    monkeypatch.setenv("MONITOR_LEDGER_COUNCILS", "other" if allowed else "")
    genesis = _ledger_entry(0, {"chain_id": "ledger-test"}, None)
    requests = []

    async def upstream(request):
        args = json.loads(request.content)
        requests.append(args)
        response = _api_ledger_response([genesis], args).json()
        response["council_id"] = args.get("council_id", "default")
        return httpx.Response(200, json=response)

    async with api_ledger_client(upstream) as client:
        for validate in ("false", "true"):
            listing = await client.get(
                "/api/ledger", params={"council_id": "other", "validate": validate}
            )
            assert bool(listing.json()["entries"]) is allowed
        detail = await client.get("/api/ledger/ledger-test/0", params={"council_id": "other"})
        assert detail.status_code == (200 if allowed else 404)
    assert all((request.get("council_id") == "other") is allowed for request in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selection", [{"council_id": "named-council"}, {"chain_id": "ledger-other"}]
)
async def test_api_ledger_verification_requires_confirmed_scope(api_ledger_client, selection):
    genesis = _ledger_entry(0, {"chain_id": "ledger-test"}, None)

    async def upstream(request):
        return _api_ledger_response([genesis], json.loads(request.content))

    async with api_ledger_client(upstream) as client:
        response = await client.get("/api/ledger", params={"validate": "true", **selection})

    data = response.json()
    assert data["validation_mode"] == "partial"
    assert data["summary"]["validated_entry_count"] == 0
    assert data["summary"]["invalid_chain_count"] == 0
    assert data["chains"] == []
    assert data["entries"] == []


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


@pytest.mark.asyncio
@pytest.mark.parametrize("validate", [False, True])
async def test_file_ledger_council_selection_applies_to_entries_verification_and_detail(
    upstream_app, monkeypatch, tmp_path, validate
):
    from monitor.server.main import build_app

    for name, chain, creator in (
        ("arbitrary-name", "ledger-council-a", "council-a"),
        ("other", "ledger-council-b", "council-b"),
        ("ledger-council-c", "archive", ""),
    ):
        payload = {"chain_id": chain}
        if creator:
            payload["creator_id"] = creator
        genesis = _ledger_entry(0, payload, None)
        (tmp_path / f"{name}.jsonl").write_text(json.dumps(genesis) + "\n")

    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "files")
    monkeypatch.setenv("MONITOR_LEDGER_PATHS", str(tmp_path / "*.jsonl"))
    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    app = build_app(upstream_transport=httpx.ASGITransport(app=upstream_app))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://monitor"
    ) as client:
        selected = {"council_id": "council-a", "validate": validate}
        page = (await client.get("/api/ledger", params=selected)).json()
        assert [chain["chain_id"] for chain in page["chains"]] == ["ledger-council-a"]
        assert [entry["chain_id"] for entry in page["entries"]] == ["ledger-council-a"]
        assert page["summary"]["validated_entry_count"] == 1
        assert page["validation_mode"] == ("full" if validate else "fast")
        assert (
            await client.get("/api/ledger/ledger-council-a/0", params=selected)
        ).status_code == 200
        assert (
            await client.get("/api/ledger/ledger-council-b/0", params=selected)
        ).status_code == 404

        missing = (
            await client.get("/api/ledger", params={"council_id": "council-c", "validate": True})
        ).json()
        assert missing["entries"] == missing["chains"] == []
        assert missing["summary"]["validated_entry_count"] == 0
        assert missing["validation_mode"] == "partial"
        assert "unavailable" in missing["error"]
        assert (
            await client.get("/api/ledger/archive/0", params={"council_id": "council-c"})
        ).status_code == 404
        all_chains = (await client.get("/api/ledger")).json()["chains"]
        assert {chain["chain_id"] for chain in all_chains} == {
            "ledger-council-a",
            "ledger-council-b",
            "archive",
        }
        assert (await client.get("/api/ledger/archive/0")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("refused_call", [2, 3])
async def test_api_ledger_verification_surfaces_denied_pages(api_ledger_client, refused_call):
    head = _ledger_entry(0, {"chain_id": "ledger-test"}, None)
    calls = 0

    async def upstream(request):
        nonlocal calls
        calls += 1
        if calls == refused_call:
            return httpx.Response(200, json={"error": "private upstream detail"})
        return _api_ledger_response([head], json.loads(request.content))

    async with api_ledger_client(upstream) as client:
        response = await client.get("/api/ledger", params={"validate": "true"})

    assert response.status_code == 503
    assert response.json() == {"error": "ledger_unavailable"}
    assert calls == refused_call


@pytest.mark.asyncio
async def test_scoped_ledger_reader_observes_verification_deadline(monkeypatch):
    from monitor.server import ledger_api

    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setenv("MONITOR_LEDGER_AGENT_TOKEN", "scoped-monitor")
    monkeypatch.setattr(ledger_api, "_call_mcp_tool", stalled)
    async with httpx.AsyncClient() as client, asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            await ledger_api._call_tool(
                client,
                "https://council",
                "council_ledger_page",
                {"limit": 1},
                deadline=asyncio.get_running_loop().time(),
            )
