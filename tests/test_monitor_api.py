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
        detail = await client.get(
            "/api/ledger/ledger-council-test/1", params={"content_hash": submitted["content_hash"]}
        )
        changed = await client.get(
            "/api/ledger/ledger-council-test/1", params={"content_hash": genesis["content_hash"]}
        )
        assert changed.status_code == 409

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
        200,
        json={
            "chain_id": "ledger-test",
            "head_sequence": head,
            "entries": page,
            "next_cursor": start - len(page) if start >= len(page) else None,
        },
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
        entries.append(
            _ledger_entry(
                sequence, {"chain_id": "ledger-test", "intent_id": f"i-{sequence}"}, previous
            )
        )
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
async def test_scoped_ledger_checks_signatures_and_pins_detail(api_ledger_client, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(key, chain_id="ledger-test")
    monkeypatch.setenv("MONITOR_LEDGER_COUNCILS", "other")
    monkeypatch.setenv(
        "MONITOR_LEDGER_PUBLIC_KEYS", "hex:" + key.public_key().public_bytes_raw().hex()
    )

    def upstream(request):
        args = json.loads(request.content)
        assert args["council_id"] == "other"
        return httpx.Response(
            200, json={**_api_ledger_response(entries, args).json(), "council_id": "other"}
        )

    async with api_ledger_client(upstream) as client:
        params = {"council_id": "other", "validate": "true"}
        full = (await client.get("/api/ledger", params=params)).json()
        assert full["summary"]["signatures_verified"]
        entries[0]["signatures"] = []
        broken = (await client.get("/api/ledger", params=params)).json()
        assert broken["summary"]["invalid_chain_count"] == 1
        assert not broken["summary"]["signatures_verified"]
        detail = await client.get(
            "/api/ledger/ledger-test/0",
            params={"council_id": "other", "content_hash": entries[0]["content_hash"]},
        )
        assert detail.json()["signature_valid"] is False
        stale = await client.get(
            "/api/ledger/ledger-test/0",
            params={"council_id": "other", "content_hash": entries[1]["content_hash"]},
        )
        assert stale.status_code == 409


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


def _signed_ledger_entries(
    private, count: int = 2, *, chain_id: str = "ledger-council-test"
) -> list[dict]:
    """Chain of real Ed25519-signed entries, oldest first."""
    entries: list[dict] = []
    previous = None
    for sequence in range(count):
        payload = {"intent_id": f"intent-{sequence}"} if sequence else {"chain_id": chain_id}
        entry = _ledger_entry(sequence, payload, previous)
        digest = bytes.fromhex(entry["content_hash"].split(":", 1)[1])
        entry["signatures"] = [
            {"signer_id": "council-key", "signature_hex": private.sign(digest).hex()}
        ]
        entries.append(entry)
        previous = entry["content_hash"]
    return entries


def _forge_payload(entry: dict) -> None:
    """Rewrite the payload and re-hash so only the signature can tell."""
    entry["payload"] = {"intent_id": "FORGED"}
    content = {
        key: entry[key]
        for key in ("sequence", "entry_type", "payload", "timestamp", "previous_hash")
    }
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    entry["content_hash"] = f"sha256:{digest}"


def _council_with_ledger(entries_oldest_first: list[dict]) -> FastAPI:
    """Upstream that answers council_ledger_page the way the NAT debug endpoint does."""
    app = FastAPI()
    newest_first = list(reversed(entries_oldest_first))
    head_sequence = newest_first[0]["sequence"]

    @app.post("/debug/tools/call/council_ledger_page")
    async def ledger_page(request: Request):
        body = json.loads(await request.body())
        cursor = body.get("cursor")
        start = head_sequence if cursor is None else min(int(cursor), head_sequence)
        page = [e for e in newest_first if e["sequence"] <= start][: int(body.get("limit", 50))]
        older = page[-1]["sequence"] - 1 if page else -1
        return {
            "result": {
                "chain_id": "ledger-council-test",
                "head_sequence": head_sequence,
                "entries": page,
                "next_cursor": older if older >= 0 else None,
            }
        }

    return app


@pytest.mark.asyncio
async def test_ledger_api_source_verifies_signatures_with_trusted_keys(monkeypatch):
    """MONITOR_LEDGER_SOURCE=api must apply MONITOR_LEDGER_PUBLIC_KEYS exactly like
    file mode: a re-hashed head that no longer verifies is a broken chain."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from monitor.server.main import build_app

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private)
    _forge_payload(entries[1])
    council = _council_with_ledger(entries)

    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_LEDGER_API_URL", "http://council")
    monkeypatch.setenv(
        "MONITOR_LEDGER_PUBLIC_KEYS",
        "hex:" + private.public_key().public_bytes_raw().hex(),
    )
    app = build_app(
        upstream_url="http://council/mcp",
        upstream_health_url="http://council/healthz",
        upstream_transport=httpx.ASGITransport(app=council),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        listing = await client.get("/api/ledger")
        forged = await client.get("/api/ledger/ledger-council-test/1")
        genuine = await client.get(
            "/api/ledger/ledger-council-test/0", params={"content_hash": entries[0]["content_hash"]}
        )
        different = await client.get(
            "/api/ledger/ledger-council-test/0", params={"content_hash": entries[1]["content_hash"]}
        )
        assert different.status_code == 409
        broken_only = await client.get("/api/ledger", params={"integrity": "broken"})

    assert listing.status_code == 200
    payload = listing.json()
    assert payload["chains"][0]["is_valid"] is False
    assert payload["chains"][0]["broken_at"] == 1
    assert payload["summary"]["invalid_chain_count"] == 1
    by_sequence = {row["sequence"]: row for row in payload["entries"]}
    assert by_sequence[1]["hash_valid"] is True
    assert by_sequence[1]["signature_valid"] is False
    assert by_sequence[0]["signature_valid"] is True
    assert forged.json()["signature_valid"] is False
    assert genuine.json()["signature_valid"] is True
    assert [row["sequence"] for row in broken_only.json()["entries"]] == [1]


@pytest.mark.asyncio
async def test_ledger_api_summary_reflects_failed_older_signature(monkeypatch):
    """A verified-bad older entry must not sit under a chain reported as valid:
    the API summary is built from the head, but failures seen in the fetched
    page have to fold into is_valid / broken_at / invalid_chain_count."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from monitor.server.main import build_app

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private)
    entries[0]["signatures"] = []  # strip only the older entry; head stays genuine
    council = _council_with_ledger(entries)

    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_LEDGER_API_URL", "http://council")
    monkeypatch.setenv(
        "MONITOR_LEDGER_PUBLIC_KEYS",
        "hex:" + private.public_key().public_bytes_raw().hex(),
    )
    app = build_app(
        upstream_url="http://council/mcp",
        upstream_health_url="http://council/healthz",
        upstream_transport=httpx.ASGITransport(app=council),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        fast = await client.get("/api/ledger")
        full = await client.get("/api/ledger", params={"validate": "true"})
        broken_only = await client.get(
            "/api/ledger", params={"validate": "true", "integrity": "broken"}
        )

    for response in (fast, full, broken_only):
        assert response.status_code == 200
        payload = response.json()
        assert payload["chains"][0]["is_valid"] is False
        assert payload["chains"][0]["broken_at"] == 0
        assert payload["summary"]["invalid_chain_count"] == 1
        assert payload["summary"]["valid_chain_count"] == 0
    rows = {row["sequence"]: row for row in full.json()["entries"]}
    assert rows[0]["signature_valid"] is False
    assert rows[1]["signature_valid"] is True
    assert [row["sequence"] for row in broken_only.json()["entries"]] == [0]


@pytest.mark.asyncio
async def test_ledger_api_full_validation_walks_past_the_first_page(monkeypatch):
    """validate=true must reach a failure that sits beyond the display page."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import monitor.server.ledger_api as ledger_api
    from monitor.server.main import build_app

    monkeypatch.setattr(ledger_api, "COUNCIL_PAGE_LIMIT", 1)
    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=3)
    entries[0]["signatures"] = []  # oldest entry, two pages below the head
    council = _council_with_ledger(entries)

    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_LEDGER_API_URL", "http://council")
    monkeypatch.setenv(
        "MONITOR_LEDGER_PUBLIC_KEYS",
        "hex:" + private.public_key().public_bytes_raw().hex(),
    )
    app = build_app(
        upstream_url="http://council/mcp",
        upstream_health_url="http://council/healthz",
        upstream_transport=httpx.ASGITransport(app=council),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://monitor") as client:
        fast = await client.get("/api/ledger")
        full = await client.get("/api/ledger", params={"validate": "true"})

    # The fast view only sees the head page, and says so.
    fast_chain = fast.json()["chains"][0]
    assert fast_chain["is_valid"] is True
    assert fast_chain["fully_validated"] is False
    assert [row["sequence"] for row in fast.json()["entries"]] == [2]
    # Full validation walked to sequence 0 and found the stripped signature.
    full_chain = full.json()["chains"][0]
    assert full_chain["is_valid"] is False
    assert full_chain["broken_at"] == 0
    assert full_chain["fully_validated"] is True
    assert full_chain["signatures_verified"] is False
    assert full.json()["summary"]["invalid_chain_count"] == 1


def _relink(entry: dict, previous_hash: str, private) -> None:
    """Point ``entry`` at ``previous_hash`` and re-hash + re-sign it, so the
    entry is individually valid and only its link can be wrong."""
    entry["previous_hash"] = previous_hash
    content = {
        key: entry[key]
        for key in ("sequence", "entry_type", "payload", "timestamp", "previous_hash")
    }
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    entry["content_hash"] = f"sha256:{digest}"
    entry["signatures"] = [
        {"signer_id": "council-key", "signature_hex": private.sign(bytes.fromhex(digest)).hex()}
    ]


@pytest.mark.asyncio
async def test_ledger_api_full_validation_checks_links_across_pages(monkeypatch):
    """A broken link that straddles a page boundary must still break the chain."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import monitor.server.ledger_api as ledger_api
    from monitor.server.main import build_app

    monkeypatch.setattr(ledger_api, "COUNCIL_PAGE_LIMIT", 2)  # pages: [3,2] [1,0]
    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=4)
    _relink(entries[2], "sha256:" + "0" * 64, private)  # 2 -> 1 edge is wrong
    _relink(entries[3], entries[2]["content_hash"], private)  # 3 -> 2 stays right
    council = _council_with_ledger(entries)

    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_LEDGER_API_URL", "http://council")
    monkeypatch.setenv(
        "MONITOR_LEDGER_PUBLIC_KEYS",
        "hex:" + private.public_key().public_bytes_raw().hex(),
    )
    app = build_app(
        upstream_url="http://council/mcp",
        upstream_health_url="http://council/healthz",
        upstream_transport=httpx.ASGITransport(app=council),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://monitor"
    ) as client:
        full = await client.get("/api/ledger", params={"validate": "true"})

    chain = full.json()["chains"][0]
    assert chain["fully_validated"] is True
    assert chain["is_valid"] is False
    assert chain["broken_at"] == 1
    assert chain["signatures_verified"] is False


@pytest.mark.asyncio
async def test_ledger_api_full_validation_catches_a_spliced_genesis(monkeypatch):
    """A genuine, signed but different genesis under an unchanged sequence 1
    must break the chain even when the two sit on different pages."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import monitor.server.ledger_api as ledger_api
    from monitor.server.main import build_app

    monkeypatch.setattr(ledger_api, "COUNCIL_PAGE_LIMIT", 1)
    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=3)
    entries[0]["payload"] = {"intent_id": "other-genesis"}
    _relink(entries[0], None, private)  # re-hashed and re-signed; sequence 1 unchanged
    council = _council_with_ledger(entries)

    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_LEDGER_API_URL", "http://council")
    monkeypatch.setenv(
        "MONITOR_LEDGER_PUBLIC_KEYS",
        "hex:" + private.public_key().public_bytes_raw().hex(),
    )
    app = build_app(
        upstream_url="http://council/mcp",
        upstream_health_url="http://council/healthz",
        upstream_transport=httpx.ASGITransport(app=council),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://monitor"
    ) as client:
        full = await client.get("/api/ledger", params={"validate": "true"})

    chain = full.json()["chains"][0]
    assert chain["fully_validated"] is True
    assert chain["signatures_verified"] is False
    assert chain["is_valid"] is False
    assert chain["broken_at"] == 0


@pytest.mark.asyncio
async def test_ledger_api_full_validation_requires_genesis_identity(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import monitor.server.ledger_api as ledger_api

    monkeypatch.setattr(ledger_api, "COUNCIL_PAGE_LIMIT", 1)
    key = Ed25519PrivateKey.generate()
    keys = [key.public_key().public_bytes_raw()]
    for chain_id in ("ledger-council-test", "another-ledger"):
        entries = _signed_ledger_entries(key, chain_id=chain_id)
        council = _council_with_ledger(entries)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=council)) as client:
            result = await ledger_api.load_ledger_page_from_api(
                client, "http://council", limit=1, validate=True, public_keys=keys
            )
        chain = result["chains"][0]
        matches = chain_id == chain["chain_id"]
        assert chain["fully_validated"] is True
        assert chain["is_valid"] is matches
        assert chain["signatures_verified"] is matches
        assert chain["broken_at"] == (None if matches else 0)


@pytest.mark.asyncio
async def test_ledger_api_full_validation_marks_a_clean_chain_verified(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import monitor.server.ledger_api as ledger_api
    from monitor.server.main import build_app

    monkeypatch.setattr(ledger_api, "COUNCIL_PAGE_LIMIT", 1)
    private = Ed25519PrivateKey.generate()
    council = _council_with_ledger(_signed_ledger_entries(private, count=3))
    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("MONITOR_LEDGER_SOURCE", "api")
    monkeypatch.setenv("MONITOR_LEDGER_API_URL", "http://council")
    monkeypatch.setenv(
        "MONITOR_LEDGER_PUBLIC_KEYS",
        "hex:" + private.public_key().public_bytes_raw().hex(),
    )
    app = build_app(
        upstream_url="http://council/mcp",
        upstream_health_url="http://council/healthz",
        upstream_transport=httpx.ASGITransport(app=council),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://monitor"
    ) as client:
        full = await client.get("/api/ledger", params={"validate": "true"})
    chain = full.json()["chains"][0]
    assert chain["is_valid"] is True
    assert chain["fully_validated"] is True
    assert chain["signatures_verified"] is True
    assert full.json()["summary"]["signatures_verified"] is True


@pytest.mark.asyncio
async def test_unavailable_key_blocks_ledger_until_export_and_keeps_dashboard_online(
    upstream_app, monkeypatch, tmp_path
):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from monitor.server.main import build_app

    monkeypatch.delenv("MONITOR_DASHBOARD_PASSWORD", raising=False)
    key_path = tmp_path / "council.pub"
    monkeypatch.setenv("MONITOR_LEDGER_PUBLIC_KEYS", str(key_path))
    monkeypatch.setenv("MONITOR_LEDGER_PATHS", str(tmp_path / "ledger.jsonl"))
    app = build_app(
        upstream_url="http://upstream/mcp", upstream_transport=httpx.ASGITransport(app=upstream_app)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://monitor"
    ) as client:
        for path in ("/api/ledger", "/api/ledger/chain/0"):
            assert (await client.get(path)).status_code == 503
        assert (await client.get("/api/metrics")).status_code == 200
        key_path.write_text(Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex())
        assert (await client.get("/api/ledger")).status_code == 200
        assert len(app.state.ledger_public_keys) == 1


def test_full_file_page_uses_verified_snapshot(tmp_path, monkeypatch):
    from monitor.server import ledger

    path = tmp_path / "ledger.jsonl"
    entries = [_ledger_entry(0, {"chain_id": "local"}, None)]
    entries.append(_ledger_entry(1, {"intent_id": "original"}, entries[0]["content_hash"]))
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    load_chain = ledger._load_chain

    def load_and_rotate(*args):
        snapshot = load_chain(*args)
        changed = _ledger_entry(1, {"intent_id": "replacement"}, entries[0]["content_hash"])
        path.write_text("".join(json.dumps(entry) + "\n" for entry in [entries[0], changed]))
        return snapshot

    monkeypatch.setattr(ledger, "_load_chain", load_and_rotate)
    result = ledger.load_ledger_page(patterns=[str(path)], validate=True, query="original", limit=1)
    assert result["chains"][0]["fully_validated"]
    assert [row["content_hash"] for row in result["entries"]] == [entries[1]["content_hash"]]


def test_dashboard_script_treats_failed_signature_as_broken():
    """No JS runtime in the test env: pin the predicate the ledger renderers use."""
    from monitor.server.main import STATIC_DIR

    script = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "content_hash: contentHash" in script
    assert "JSON.stringify([entry.chain_id, entry.sequence, entry.content_hash])" in script
    assert '"hash + link ok"' in script
    assert "Metadata (outside the signed content hash)" in script
    assert 'detail: "signature verification failed"' in script
    assert 'entry.signature_valid === false) return { cls: "broken"' in script
    for renderer in ("function renderLedgerRow(entry) {", "function renderLedgerDetail(entry) {"):
        body = script.split(renderer, 1)[1].split("\n}\n", 1)[0]
        assert "ledgerEntryIntegrity(entry)" in body, renderer
        assert "ledgerSignatureLabel(entry)" in body, renderer


async def _load_scripted_ledger(entries, pages, public_keys, *, display_rows=None, **options):
    """Script the history walk independently of the initial head and display reads."""
    from monitor.server.ledger_api import load_ledger_page_from_api

    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            page = {"entries": entries[-1:], "head_sequence": len(entries) - 1}
        elif len(calls) == 2:
            rows = (
                display_rows
                if display_rows is not None
                else list(reversed(entries))[: body["limit"]]
            )
            page = {"entries": rows, "next_cursor": rows[-1]["sequence"] - 1}
        else:
            # A faulty implementation must not hang the test runner.
            assert len(calls) <= len(entries) + 3, "validation exceeded sequence call budget"
            index = min(len(calls) - 3, len(pages) - 1)
            page = pages[index]
        return httpx.Response(
            200,
            json={
                "result": {
                    "chain_id": "ledger-council-test",
                    "head_sequence": len(entries) - 1,
                    **page,
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await load_ledger_page_from_api(
            client, "http://council", limit=1, validate=True, public_keys=public_keys, **options
        )
    return result, calls


@pytest.mark.asyncio
async def test_ledger_api_full_walk_rejects_a_stale_display_digest():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from monitor.server.ledger_api import _encode_cursor

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=3)
    stale_row = {**entries[1], "content_hash": "old-display-digest"}
    result, _ = await _load_scripted_ledger(
        entries,
        [{"entries": entries[::-1], "next_cursor": None}],
        [private.public_key().public_bytes_raw()],
        cursor=_encode_cursor({"ledger-council-test": 2}),
        display_rows=[stale_row],
    )
    assert result.get("error")
    assert result["entries"] == []
    assert result["summary"]["valid_chain_count"] == 0


@pytest.mark.asyncio
async def test_ledger_api_full_walk_returns_display_signatures_from_verified_rows():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from monitor.server.ledger_api import _encode_cursor

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=3)
    row_without_signatures = {**entries[1], "signatures": []}
    result, _ = await _load_scripted_ledger(
        entries,
        [{"entries": entries[::-1], "next_cursor": None}],
        [private.public_key().public_bytes_raw()],
        cursor=_encode_cursor({"ledger-council-test": 2}),
        display_rows=[row_without_signatures],
    )
    assert result["chains"][0]["signatures_verified"] is True
    (row,) = result["entries"]
    assert row["sequence"] == 1
    assert row["content_hash"] == entries[1]["content_hash"]
    assert row["signature_valid"] is True
    assert row["signature_count"] == 1
    assert row["signer_ids"] == ["council-key"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sequences",
    [[3, 1, 1, 0], [3, 2, 0], [3, 2, 2, 1, 0], [3, 1, 2, 0], [4, 3, 2, 1, 0]],
)
async def test_ledger_api_full_walk_requires_exact_sequence_coverage(sequences):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=5)
    result, _calls = await _load_scripted_ledger(
        entries[:4],
        [{"entries": [entries[n] for n in sequences], "next_cursor": None}],
        [private.public_key().public_bytes_raw()],
    )
    assert result.get("error")
    assert result["summary"]["valid_chain_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_sequence", [-1, 4, 1.5, 3.0, "3", True, None])
async def test_ledger_api_full_walk_rejects_malformed_sequence(bad_sequence):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=4)
    rows = [dict(e) for e in reversed(entries)]
    rows[0]["sequence"] = bad_sequence
    result, _calls = await _load_scripted_ledger(
        entries, [{"entries": rows, "next_cursor": None}], [private.public_key().public_bytes_raw()]
    )
    assert result.get("error")


@pytest.mark.asyncio
@pytest.mark.parametrize("next_cursor", [3, 4, -1, None, "2", 2.0, True, {}, 1])
async def test_ledger_api_full_walk_rejects_nonprogressing_or_misaligned_cursor(next_cursor):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=4)
    result, calls = await _load_scripted_ledger(
        entries,
        [{"entries": entries[-1:], "next_cursor": next_cursor}],
        [private.public_key().public_bytes_raw()],
    )
    assert result.get("error")
    assert len(calls) == 3  # stop at the first bad cursor, before another request


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_page", [{"entries": [], "next_cursor": None}, {"entries": {}}, {}])
async def test_ledger_api_full_walk_rejects_early_eof(bad_page):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=4)
    result, _calls = await _load_scripted_ledger(
        entries, [bad_page], [private.public_key().public_bytes_raw()]
    )
    assert result.get("error")


@pytest.mark.asyncio
async def test_ledger_api_full_walk_rejects_oversized_page(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import monitor.server.ledger_api as ledger_api

    monkeypatch.setattr(ledger_api, "COUNCIL_PAGE_LIMIT", 2)
    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=4)
    result, _calls = await _load_scripted_ledger(
        entries,
        [{"entries": list(reversed(entries)), "next_cursor": None}],
        [private.public_key().public_bytes_raw()],
    )
    assert result.get("error")


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted", [True, False])
async def test_ledger_api_full_walk_large_rotated_chain_preserves_display(trusted):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    rotated = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=205)
    for entry in entries[100:]:
        _relink(entry, entry["previous_hash"], rotated)
    council = _council_with_ledger(entries)
    from monitor.server.ledger_api import load_ledger_page_from_api

    keys = [key.public_key().public_bytes_raw() for key in (private, rotated)] if trusted else None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=council)) as client:
        fast = await load_ledger_page_from_api(client, "http://council", limit=2, public_keys=keys)
        full = await load_ledger_page_from_api(
            client, "http://council", limit=2, validate=True, public_keys=keys
        )
        filtered = await load_ledger_page_from_api(
            client, "http://council", limit=2, validate=True, public_keys=keys, query="intent-203"
        )
        second = await load_ledger_page_from_api(
            client,
            "http://council",
            limit=2,
            validate=True,
            public_keys=keys,
            cursor=full["next_cursor"],
        )
    assert full["chains"][0]["is_valid"] is True
    assert full["chains"][0]["fully_validated"] is True
    assert full["chains"][0]["signatures_verified"] is trusted
    assert fast["chains"][0]["fully_validated"] is False
    assert fast["chains"][0]["signatures_verified"] is False
    assert full["entries"] == fast["entries"]
    assert full["next_cursor"] == fast["next_cursor"]
    assert [e["sequence"] for e in second["entries"]] == [202, 201]
    assert [e["sequence"] for e in filtered["entries"]] == [203]


@pytest.mark.asyncio
@pytest.mark.parametrize("next_cursor", [-1, 0, 1, "0", True])
async def test_ledger_api_full_walk_rejects_cursor_past_genesis(next_cursor):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=1)
    result, _calls = await _load_scripted_ledger(
        entries, [{"entries": entries, "next_cursor": next_cursor}], None
    )
    assert result.get("error")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "head_page",
    [
        {"entries": []},
        {"head_sequence": -2, "entries": []},
        {"head_sequence": 0.0, "entries": []},
        {"head_sequence": "0", "entries": []},
        {"head_sequence": True, "entries": []},
        {"head_sequence": 0, "entries": []},
        {"head_sequence": -1},
        {"head_sequence": -1, "entries": [{}]},
        {"head_sequence": 0, "entries": [{"sequence": True}]},
        {"head_sequence": 0, "entries": [{"sequence": 1}]},
        {"head_sequence": 0, "entries": [None]},
        {"head_sequence": -1, "entries": {}},
    ],
)
async def test_ledger_api_rejects_inconsistent_or_malformed_head(head_page):
    from monitor.server.ledger_api import load_ledger_page_from_api

    def respond(request):
        return httpx.Response(200, json={"result": {"chain_id": "test", **head_page}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await load_ledger_page_from_api(client, "http://council", validate=True)
    assert result.get("error")
    assert result["summary"]["valid_chain_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("validate", [True, False])
async def test_ledger_api_empty_chain_validation_is_explicit(validate):
    from monitor.server.ledger_api import load_ledger_page_from_api

    def respond(request):
        return httpx.Response(
            200, json={"result": {"chain_id": "test", "head_sequence": -1, "entries": []}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await load_ledger_page_from_api(client, "http://council", validate=validate)
    assert "error" not in result
    assert result["entries"] == []
    assert result["summary"]["entry_count"] == 0
    assert result["chains"][0]["fully_validated"] is validate
    assert result["chains"][0]["signatures_verified"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("older_sequences", [[0], [1, 1, 0], [], [-1], [True, 0]])
async def test_ledger_api_full_walk_requires_continuity_across_pages(older_sequences):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=4)
    rows = [dict(entries[max(0, int(n))], sequence=n) for n in older_sequences]
    result, calls = await _load_scripted_ledger(
        entries,
        [{"entries": entries[2:][::-1], "next_cursor": 1}, {"entries": rows, "next_cursor": None}],
        [private.public_key().public_bytes_raw()],
    )
    assert result.get("error")
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_ledger_api_full_walk_rejects_chain_switch():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=1)
    result, calls = await _load_scripted_ledger(
        entries,
        [{"entries": entries, "next_cursor": None, "chain_id": "different-chain"}],
        [private.public_key().public_bytes_raw()],
    )
    assert result.get("error")
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_ledger_api_full_validation_reports_busy_and_deadline(monkeypatch):
    import asyncio

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from monitor.server import ledger_api

    private = Ed25519PrivateKey.generate()
    entries = _signed_ledger_entries(private, count=2)
    lock = asyncio.Lock()
    keys = [private.public_key().public_bytes_raw()]
    async with lock:
        busy, calls = await _load_scripted_ledger(entries, [], keys, validation_lock=lock)
    assert busy["error"] == "ledger validation already in progress"
    assert len(calls) == 2

    # Stall the actual history request, after both head and display reads.
    async def scripted(request):
        calls.append(json.loads(request.content))
        if len(calls) > 2:
            await asyncio.Event().wait()
        return _api_ledger_response(entries, calls[-1])

    calls.clear()
    monkeypatch.setattr(ledger_api, "MAX_VALIDATION_SECONDS", 0.1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(scripted)) as client:
        timed_out = await asyncio.wait_for(
            ledger_api.load_ledger_page_from_api(
                client, "http://council", validate=True, public_keys=keys, validation_lock=lock
            ),
            timeout=2,
        )
    assert timed_out["validation_mode"] == "partial"
    assert not timed_out["summary"]["signatures_verified"]
    assert len(calls) == 3
    assert not lock.locked()


@pytest.mark.asyncio
async def test_ledger_api_validation_propagates_unavailable_history():
    from monitor.server.ledger_api import LedgerUnavailableError

    entries = [_ledger_entry(0, {"chain_id": "ledger-council-test"}, None)]
    with pytest.raises(LedgerUnavailableError, match=r"^council ledger API unavailable$"):
        await _load_scripted_ledger(entries, [{"error": "private upstream detail"}], None)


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
