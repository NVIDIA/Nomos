# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Council Monitor dashboard, audit views and health endpoints."""

from __future__ import annotations

import asyncio
import base64
import csv
import hmac
import io
import logging
import os
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from monitor.server.ledger import get_ledger_entry, load_ledger_page, load_trusted_public_keys
from monitor.server.ledger_api import (
    LedgerUnavailableError,
    get_ledger_entry_from_api,
    load_ledger_page_from_api,
)
from monitor.server.metrics import MetricsRegistry, Snapshot
from monitor.server.redis_stats import RedisStatsReader, RedisStatsUnavailableError
from nomos_runtime import (
    ClientTLSConfig,
    SecretCheck,
    is_known_insecure_secret,
    require_secure_url,
    require_strict_client,
    strict_transport_profile,
    validate_deployment_preflight,
)

# nomos_runtime.redis_client (and `redis`) are imported lazily in
# _build_stats_reader — the lean monitor image only ships `redis` for the
# opt-in stats path, so a top-level import would crash the default build.

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("council-monitor")

DEFAULT_UPSTREAM = "http://localhost:9901/mcp"
DEFAULT_HEALTH_PATH = "/debug/tools/list"
DEFAULT_DASHBOARD_USER = "admin"
HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE.parent / "static"


def _derive_health_url(upstream_mcp_url: str) -> str:
    """Use the council's `/debug/tools/list` endpoint for upstream liveness.

    It's the cheapest non-auth call the council exposes and shares the same
    host as `/mcp`, so we can derive it from the configured upstream.
    """
    base = upstream_mcp_url.rsplit("/mcp", 1)[0] or upstream_mcp_url
    return base.rstrip("/") + DEFAULT_HEALTH_PATH


def _build_stats_reader(window_seconds: float, history_limit: int) -> RedisStatsReader:
    """Build the reader for the configured Redis telemetry stream."""
    try:
        from nomos_runtime.redis_client import RedisConnectionConfig, create_redis_client
    except ImportError as exc:
        raise RedisStatsUnavailableError("The Redis client dependency is unavailable") from exc
    nodes = tuple(_split_env_list(os.environ.get("MONITOR_REDIS_SENTINEL_NODES", "")))
    tls = ClientTLSConfig.from_env("MONITOR_REDIS")
    require_strict_client(
        tls,
        label="monitor Redis",
        strict=strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE")),
    )
    username = os.environ.get("MONITOR_REDIS_USERNAME", "")
    password = os.environ.get("MONITOR_REDIS_PASSWORD", "")
    if not username or username == "default" or not password:
        raise RedisStatsUnavailableError(
            "Monitor Redis telemetry requires a named reader and its password"
        )
    try:
        config = RedisConnectionConfig(
            mode=os.environ.get("MONITOR_REDIS_MODE", "standalone").strip() or "standalone",
            host=os.environ.get("MONITOR_REDIS_HOST", "localhost"),
            port=int(os.environ.get("MONITOR_REDIS_PORT", "6379")),
            username=username,
            password=password,
            sentinel_service_name=os.environ.get("MONITOR_REDIS_SENTINEL_SERVICE_NAME", ""),
            sentinel_nodes=nodes,
            sentinel_username=os.environ.get("MONITOR_REDIS_SENTINEL_USERNAME") or username,
            sentinel_password=os.environ.get("MONITOR_REDIS_SENTINEL_PASSWORD", ""),
            tls=tls.enabled,
            tls_ca_file=tls.ca_file,
            tls_cert_file=tls.cert_file,
            tls_key_file=tls.key_file,
            tls_verify_hostname=tls.verify_hostname,
            tls_minimum_version=tls.minimum_version,
        )
        client = create_redis_client(config)
    except Exception as exc:
        raise RedisStatsUnavailableError(
            f"Could not initialize the Redis telemetry reader ({type(exc).__name__})"
        ) from exc
    stream = os.environ.get("MONITOR_STATS_STREAM", "nomos:council:telemetry")
    logger.info("monitor stats source: redis stream %s (mode=%s)", stream, config.mode)
    return RedisStatsReader(
        client, stream=stream, window_seconds=window_seconds, history_limit=history_limit
    )


class NoStoreStaticMiddleware(BaseHTTPMiddleware):
    """Same dev-friendly cache headers Chamber uses for its SPA shell."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response


class DashboardBasicAuthMiddleware(BaseHTTPMiddleware):
    """Protect the browser dashboard while leaving health checks available."""

    async def dispatch(self, request: Request, call_next):
        if not _is_dashboard_path(request.url.path):
            return await call_next(request)

        password = getattr(request.app.state, "dashboard_password", "")
        if not password:
            return await call_next(request)

        expected_user = getattr(request.app.state, "dashboard_user", DEFAULT_DASHBOARD_USER)
        if _has_valid_basic_auth(
            request.headers.get("authorization", ""),
            expected_user=expected_user,
            expected_password=password,
        ):
            return await call_next(request)

        return _basic_auth_challenge()


def _is_dashboard_path(path: str) -> bool:
    return path in {"/", "/api", "/static"} or path.startswith(("/api/", "/static/"))


def _has_valid_basic_auth(
    authorization: str,
    *,
    expected_user: str,
    expected_password: str,
) -> bool:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "basic" or not token:
        return False
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8")
    except Exception:
        return False
    user, sep, password = decoded.partition(":")
    if not sep:
        return False
    return hmac.compare_digest(
        user.encode("utf-8"), expected_user.encode("utf-8")
    ) and hmac.compare_digest(password.encode("utf-8"), expected_password.encode("utf-8"))


def _basic_auth_challenge() -> Response:
    return Response(
        status_code=401,
        headers={
            "WWW-Authenticate": 'Basic realm="Nomos Monitor", charset="UTF-8"',
            "Cache-Control": "no-store",
        },
    )


def _validate_monitor_deployment_preflight(
    *,
    internal_token: str,
    dashboard_password: str,
) -> None:
    validate_deployment_preflight(
        profile=os.environ.get("NOMOS_DEPLOY_PROFILE"),
        secrets=[
            SecretCheck("MONITOR_INTERNAL_TOKEN", internal_token),
            SecretCheck("MONITOR_DASHBOARD_PASSWORD", dashboard_password),
        ],
    )


def build_app(
    *,
    upstream_url: str | None = None,
    upstream_health_url: str | None = None,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
    window_seconds: float = 60.0,
    history_limit: int = 5000,
) -> FastAPI:
    """Construct the monitor app.

    Tests inject `upstream_transport=httpx.ASGITransport(app=...)` to drive
    a fake upstream in-process. Production wires it to the council host.
    """
    upstream_url = upstream_url or os.environ.get("MONITOR_UPSTREAM", DEFAULT_UPSTREAM)
    upstream_health_url = upstream_health_url or os.environ.get(
        "MONITOR_UPSTREAM_HEALTH", _derive_health_url(upstream_url)
    )
    ledger_patterns = _split_env_list(os.environ.get("MONITOR_LEDGER_PATHS", "/app/ledger/*.jsonl"))
    # Trusted council public keys (hex:<64> or key file paths). With none
    # configured the dashboard checks hashes and links only and says so.
    ledger_key_specs = _split_env_list(os.environ.get("MONITOR_LEDGER_PUBLIC_KEYS", ""))
    ledger_public_keys = load_trusted_public_keys(ledger_key_specs)
    if not ledger_key_specs:
        logger.warning("MONITOR_LEDGER_PUBLIC_KEYS not set: ledger signatures will not be verified")
    ledger_source = os.environ.get("MONITOR_LEDGER_SOURCE", "files").strip().lower()
    if ledger_source not in {"files", "api"}:
        logger.warning("invalid MONITOR_LEDGER_SOURCE=%r; using 'files'", ledger_source)
        ledger_source = "files"
    # Default the API base to the configured Council host.
    ledger_api_url = os.environ.get(
        "MONITOR_LEDGER_API_URL",
        (upstream_url or DEFAULT_UPSTREAM).rsplit("/mcp", 1)[0],
    )
    internal_token = os.environ.get("MONITOR_INTERNAL_TOKEN", "")
    dashboard_user = os.environ.get("MONITOR_DASHBOARD_USER", DEFAULT_DASHBOARD_USER)
    dashboard_password = os.environ.get("MONITOR_DASHBOARD_PASSWORD", "")
    _validate_monitor_deployment_preflight(
        internal_token=internal_token,
        dashboard_password=dashboard_password,
    )
    stats_source = os.environ.get("MONITOR_STATS_SOURCE", "inline").strip().lower()
    require_dashboard_password = (
        stats_source == "redis"
        or os.environ.get("MONITOR_REQUIRE_DASHBOARD_PASSWORD", "").strip().lower() == "true"
    )
    if require_dashboard_password and (
        not dashboard_password.strip() or is_known_insecure_secret(dashboard_password)
    ):
        raise ValueError(
            "Set MONITOR_DASHBOARD_PASSWORD to a deployment-specific password "
            "to start the Monitor dashboard."
        )
    upstream_tls = ClientTLSConfig.from_env("MONITOR_UPSTREAM")
    strict_transport = strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE"))
    require_secure_url(
        upstream_url,
        tls=upstream_tls,
        label="MONITOR_UPSTREAM",
        strict=strict_transport,
    )
    require_secure_url(
        upstream_health_url,
        tls=upstream_tls,
        label="MONITOR_UPSTREAM_HEALTH",
        strict=strict_transport,
    )
    require_secure_url(
        ledger_api_url,
        tls=upstream_tls,
        label="MONITOR_LEDGER_API_URL",
        strict=strict_transport and ledger_source == "api",
        require_verified_https=ledger_source == "api"
        and bool(os.environ.get("MONITOR_LEDGER_AGENT_TOKEN")),
    )
    app = FastAPI(title="Council Monitor", docs_url=None, redoc_url=None)
    app.add_middleware(NoStoreStaticMiddleware)
    app.add_middleware(DashboardBasicAuthMiddleware)
    ledger_validation_lock = asyncio.Lock()
    allowed_ledger_councils = frozenset(
        _split_env_list(os.environ.get("MONITOR_LEDGER_COUNCILS", ""))
    )

    @app.exception_handler(LedgerUnavailableError)
    async def ledger_unavailable(_request: Request, _error: LedgerUnavailableError) -> JSONResponse:
        return JSONResponse({"error": "ledger_unavailable"}, status_code=503)

    @app.exception_handler(RedisStatsUnavailableError)
    async def stats_unavailable(
        _request: Request, _error: RedisStatsUnavailableError
    ) -> JSONResponse:
        return JSONResponse({"error": "stats_unavailable"}, status_code=503)

    registry = MetricsRegistry(
        window_seconds=window_seconds,
        history_limit=history_limit,
    )
    # Reuse Council connections for health probes and ledger requests.
    client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(180.0)}
    if upstream_transport is not None:
        client_kwargs["transport"] = upstream_transport
    client_kwargs.update(upstream_tls.httpx_kwargs())
    app.state.metrics = registry
    app.state.stats_reader = None
    stats_setup_failed = False
    if stats_source == "redis":
        try:
            app.state.stats_reader = _build_stats_reader(window_seconds, history_limit)
        except RedisStatsUnavailableError as exc:
            logger.warning("Monitor Redis telemetry is unavailable (%s)", exc)
            stats_setup_failed = True
    app.state.upstream = httpx.AsyncClient(**client_kwargs)
    app.state.upstream_url = upstream_url
    app.state.upstream_health_url = upstream_health_url
    app.state.ledger_patterns = ledger_patterns
    app.state.ledger_public_keys = ledger_public_keys
    app.state.ledger_source = ledger_source
    app.state.ledger_api_url = ledger_api_url
    app.state.internal_token = internal_token
    app.state.dashboard_user = dashboard_user
    app.state.dashboard_password = dashboard_password
    app.state.latency_targets_ms = _latency_targets(
        os.environ.get("MONITOR_LATENCY_TARGETS_MS", "")
    )
    logger.info("monitor ready; Council Service=%s", upstream_url)
    if app.state.dashboard_password:
        logger.info("monitor dashboard auth enabled; user=%s", app.state.dashboard_user)
    else:
        logger.info("monitor dashboard auth disabled; set MONITOR_DASHBOARD_PASSWORD to enable")

    async def stats_registry(council_id: str = "") -> MetricsRegistry:
        """The registry the dashboard reads: the Redis replay when configured."""
        if stats_setup_failed:
            raise RedisStatsUnavailableError("Redis telemetry is unavailable")
        reader: RedisStatsReader | None = app.state.stats_reader
        source = await reader.registry() if reader is not None else registry
        return await source.for_council(council_id) if council_id else source

    def source_status() -> dict[str, Any]:
        reader: RedisStatsReader | None = app.state.stats_reader
        if reader is not None:
            return reader.status()
        if stats_setup_failed:
            return {"source": "redis", "ok": False, "error": "setup failed"}
        return {"source": "inline", "ok": True, "error": ""}

    @app.get("/api/metrics")
    async def metrics(council_id: str = "") -> dict[str, Any]:
        active = await stats_registry()
        snapshot = await active.snapshot()
        view = await (await active.for_council(council_id)).snapshot() if council_id else snapshot
        body = view.to_dict()
        # The selector lists every council seen, whichever one is selected.
        body["councils"] = sorted(snapshot.by_council_total)
        body["source_status"] = source_status()
        return body

    @app.get("/api/history")
    async def history(council_id: str = "") -> dict[str, Any]:
        return await (await stats_registry(council_id)).history()

    @app.get("/api/export.csv")
    async def export_csv(council_id: str = "") -> Response:
        snap = await (await stats_registry(council_id)).snapshot()
        return Response(
            content=_snapshot_to_csv(snap),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="council-monitor-stats.csv"'},
        )

    @app.get("/api/recent")
    async def recent(limit: int = 50, council_id: str = "") -> dict[str, Any]:
        # Cap to avoid unbounded responses if a client typos a huge limit.
        limit = max(1, min(limit, 500))
        rows = await (await stats_registry(council_id)).recent(limit=limit)
        return {"rows": [row.to_dict() for row in rows]}

    def ledger_keys() -> list[bytes]:
        if ledger_key_specs and not ledger_public_keys:
            # Compose can start Monitor before Council exports its key.
            ledger_public_keys.extend(load_trusted_public_keys(ledger_key_specs))
            if not ledger_public_keys:
                raise HTTPException(503, "Ledger verification keys unavailable")
        return ledger_public_keys

    @app.get("/api/ledger")
    async def ledger(
        limit: int = 100,
        cursor: str = "",
        chain_id: str = "",
        entry_type: str = "",
        query: str = "",
        integrity: str = "",
        validate: bool = False,
        council_id: str = "",
    ) -> dict[str, Any]:
        keys = ledger_keys()
        if app.state.ledger_source == "api":
            if validate and ledger_validation_lock.locked():
                raise HTTPException(
                    status_code=503,
                    detail="Ledger verification is already in progress. Retry shortly.",
                    headers={"Retry-After": "1"},
                )
            async with ledger_validation_lock if validate else nullcontext():
                return await load_ledger_page_from_api(
                    app.state.upstream,
                    app.state.ledger_api_url,
                    limit=limit,
                    cursor=cursor,
                    chain_id=chain_id,
                    entry_type=entry_type,
                    query=query,
                    integrity=integrity,
                    validate=validate,
                    public_keys=keys,
                    council_id=council_id,
                    allowed_councils=allowed_ledger_councils,
                )
        return load_ledger_page(
            patterns=app.state.ledger_patterns,
            council_id=council_id,
            limit=limit,
            cursor=cursor,
            chain_id=chain_id,
            entry_type=entry_type,
            query=query,
            integrity=integrity,
            validate=validate,
            public_keys=keys,
        )

    @app.get("/api/ledger/{chain_id}/{sequence}")
    async def ledger_entry(
        chain_id: str, sequence: int, content_hash: str = "", council_id: str = ""
    ) -> JSONResponse:
        keys = ledger_keys()
        if app.state.ledger_source == "api":
            entry = await get_ledger_entry_from_api(
                app.state.upstream,
                app.state.ledger_api_url,
                chain_id=chain_id,
                sequence=sequence,
                public_keys=keys,
                council_id=council_id,
                allowed_councils=allowed_ledger_councils,
            )
        else:
            entry = get_ledger_entry(
                chain_id=chain_id,
                sequence=sequence,
                patterns=app.state.ledger_patterns,
                public_keys=keys,
                council_id=council_id,
            )
        if entry is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        if content_hash and entry["content_hash"] != content_hash:
            raise HTTPException(409, "Selected ledger entry has changed")
        return JSONResponse(entry)

    @app.post("/internal/council-latency")
    async def council_latency(request: Request) -> JSONResponse:
        token = app.state.internal_token
        supplied_token = request.headers.get("X-Council-Internal-Token", "")
        if not token or not hmac.compare_digest(supplied_token, token):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "error": "payload must be object"}, status_code=400)
        outcome = payload.get("outcome")
        if isinstance(outcome, str) and outcome.strip():
            await app.state.metrics.ingest_council_record(payload, entry_ts=time.time())
        else:
            # Legacy timing-only samples do not establish a completed request.
            await app.state.metrics.record_council_latency(payload)
        return JSONResponse({"ok": True})

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        password = app.state.dashboard_password
        show_diagnostics = bool(password) and _has_valid_basic_auth(
            request.headers.get("authorization", ""),
            expected_user=app.state.dashboard_user,
            expected_password=password,
        )
        upstream_ok, upstream_detail = await _probe_upstream(
            app.state.upstream, app.state.upstream_health_url
        )
        monitor_detail: dict[str, Any] = {"ok": True}
        if show_diagnostics or (not stats_setup_failed and app.state.stats_reader is None):
            monitor_detail["stats_source"] = source_status()

        upstream: dict[str, Any] = {"ok": upstream_ok}
        if show_diagnostics:
            upstream.update(upstream_detail, url=app.state.upstream_health_url)
        elif "status_code" in upstream_detail:
            upstream["status_code"] = upstream_detail["status_code"]
        elif not upstream_ok:
            upstream["error"] = "unreachable"
        return JSONResponse(
            {"monitor": monitor_detail, "upstream": upstream},
            status_code=200 if upstream_ok else 503,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/livez")
    async def livez() -> JSONResponse:
        # Liveness is independent of Council availability.
        return JSONResponse({"ok": True})

    @app.get("/debug/tools/list")
    async def debug_tools_list() -> JSONResponse:
        try:
            client: httpx.AsyncClient = app.state.upstream
            response = await client.get(app.state.upstream_health_url, timeout=5.0)
            try:
                body = response.json()
            except ValueError:
                body = {"error": response.text}
            return JSONResponse(body, status_code=response.status_code)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    @app.get("/api/config")
    async def config() -> dict[str, Any]:
        api_ledger = app.state.ledger_source == "api"
        return {
            "upstream_url": app.state.upstream_url,
            "window_seconds": registry.window_seconds,
            "ledger_public_key_count": len(app.state.ledger_public_keys),
            "stats_source": source_status()["source"],
            "ledger_source": app.state.ledger_source,
            # Only the setting in use: a file glob means nothing in API mode.
            "ledger_patterns": [] if api_ledger else list(app.state.ledger_patterns),
            "ledger_api_url": app.state.ledger_api_url if api_ledger else "",
            "latency_targets_ms": dict(app.state.latency_targets_ms),
        }

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/")
        async def root() -> HTMLResponse:
            return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))

    return app


async def _probe_upstream(client: httpx.AsyncClient, url: str) -> tuple[bool, dict[str, Any]]:
    """Ask the council whether it is up, and say why when it is not.

    The client keeps connections open between probes and the council closes
    idle ones, so the first request after a quiet spell can land on a dead
    connection. That is retried once on a fresh one; only then is it "down".
    """
    for attempt in (1, 2):
        try:
            response = await client.get(url, timeout=2.0)
            return response.status_code < 500, {"status_code": response.status_code}
        except httpx.TimeoutException as exc:
            return False, {"error": str(exc) or type(exc).__name__}
        except httpx.TransportError as exc:
            if attempt == 2:
                # Some transport errors have an empty message; the type is the reason.
                return False, {"error": str(exc) or type(exc).__name__}
        except Exception as exc:
            return False, {"error": str(exc) or type(exc).__name__}
    return False, {"error": "unreachable"}


def _snapshot_to_csv(snap: Snapshot) -> str:
    """Flatten long-term monitor stats into a durable CSV export.

    The export intentionally uses process-lifetime counters and retained
    council latency aggregates. Rolling-window fields are dashboard-only.
    """
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["section", "name", "metric", "value"])

    for metric, value in [
        ("asof_ms", snap.asof_ms),
        ("window_seconds", snap.window_seconds),
        ("completed_total", snap.completed_total),
        # Transport failures and council replies of "error", counted once each.
        ("error_total", snap.error_total),
        ("decisions_total", snap.decisions_total),
    ]:
        writer.writerow(["summary", "monitor", metric, value])
    writer.writerow(["summary", "monitor", "stats_source", snap.stats_source])

    _write_counter_rows(writer, "source_total", snap.by_source_total)
    _write_counter_rows(writer, "tool_total", snap.by_tool_total)
    _write_counter_rows(writer, "agent_total", snap.by_agent_total)
    _write_agent_tool_rows(writer, snap.by_agent_tool_total)
    _write_counter_rows(writer, "decision_outcome_total", snap.by_decision_outcome_total)
    _write_counter_rows(writer, "risk_total", snap.by_risk_total)
    _write_counter_rows(writer, "decline_reason_total", snap.by_error_class_total)
    _write_counter_rows(writer, "missing_permission_total", snap.by_missing_permission_total)
    _write_counter_rows(writer, "code_review_total", snap.by_code_review_total)
    _write_latency_rows(writer, "stage_latency", snap.council_stage_latency)
    _write_latency_rows(writer, "actor_latency", snap.council_actor_latency)
    for row in snap.llm_tokens.get("retained", {}).get("by_member", []):
        for metric in ("calls", "input", "output", "total"):
            writer.writerow(["llm_tokens", row["member_id"], metric, row[metric]])
    return out.getvalue()


def _split_env_list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _latency_targets(value: str) -> dict[str, float]:
    """Parse MONITOR_LATENCY_TARGETS_MS, e.g. `total=15000,auth=50`.

    Keys are council stage names, plus `request` for request latency
    cards. A value is the p95 the operator expects; the page colours a figure
    amber above it and red above twice it. With none set nothing is coloured.
    """
    targets: dict[str, float] = {}
    for item in _split_env_list(value):
        name, _, raw = item.partition("=")
        try:
            target = float(raw)
        except ValueError:
            logger.warning("ignoring MONITOR_LATENCY_TARGETS_MS entry %r", item)
            continue
        if name.strip() and target > 0:
            targets[name.strip()] = target
    return targets


def _write_counter_rows(writer: Any, section: str, counts: dict[str, int]) -> None:
    for name, count in sorted(counts.items()):
        writer.writerow([section, name, "count", count])


def _write_agent_tool_rows(writer: Any, agent_tools: dict[str, dict[str, int]]) -> None:
    for agent_id, counts in sorted(agent_tools.items()):
        for tool, count in sorted(counts.items()):
            writer.writerow(["agent_tool_total", agent_id, tool, count])


def _write_latency_rows(writer: Any, section: str, rows: dict[str, dict[str, Any]]) -> None:
    dimensions = {
        "role",
        "member_id",
        "provider",
        "stage",
        "tool",
        "last_decision",
    }
    for name, values in sorted(rows.items()):
        for metric, value in sorted(values.items()):
            if metric in dimensions:
                writer.writerow([section, name, metric, value])
        for metric, value in sorted(values.items()):
            if metric not in dimensions:
                writer.writerow([section, name, metric, value])


# Module-level app for `uvicorn server.main:app`.
app = build_app()
