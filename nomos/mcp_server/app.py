# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Native Starlette + StreamableHTTPSessionManager ASGI application factory."""

from __future__ import annotations

import inspect
import logging
import os
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from nomos.config.settings import _resolve_env_reference
from nomos.mcp_server.agent_auth import MCPAgentAuth, bearer_token, check_agent_token
from nomos.mcp_server.debug_routes import debug_tools_list_endpoint, healthz_endpoint
from nomos.mcp_server.delivery_trace import (
    DeliveryASGI,
    DeliverySink,
    configured_sink,
    install_handler_observers,
    observe_authorize_output,
)
from nomos.mcp_server.security import (
    BodySizeLimitMiddleware,
    StrictJsonRpcMiddleware,
    _resolve_max_request_bytes,
    build_transport_security_settings,
    install_credential_redaction,
)
from nomos.mcp_server.tools import register_server_handlers
from nomos.service.errors import DependencyUnavailableError
from nomos.service.management import resolve_allow_unauthenticated_read
from nomos.service.registry import get_registry
from nomos.service.telemetry import request_source

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_FILE = "configs/local_council_catalog.yaml"


def resolve_config_file(config_file: str | None = None) -> str:
    """Resolve the council catalog path with COUNCIL_CATALOG_PATH fallback."""
    if config_file is None or not config_file.strip():
        env_path = os.environ.get("COUNCIL_CATALOG_PATH", "").strip()
        return env_path or DEFAULT_CONFIG_FILE
    return str(_resolve_env_reference(config_file, default=config_file))


class _RequestSourceMiddleware:
    """Keep the dashboard source label local to each HTTP request and its tasks."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        source = Headers(scope=scope).get("x-council-source", "").lower()
        marker = request_source.set(source if source in {"demo", "grpc"} else "direct")
        try:
            await self.app(scope, receive, send)
        finally:
            request_source.reset(marker)


class StreamableHTTPASGIApp:
    """ASGI endpoint adapter for Starlette Route('/mcp', ...)."""

    def __init__(self, session_manager: StreamableHTTPSessionManager) -> None:
        self.session_manager = session_manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.session_manager.handle_request(scope, receive, send)


_SESSION_MANAGER_ACCEPTS_BODY_LIMIT = (
    "max_request_body_size" in inspect.signature(StreamableHTTPSessionManager.__init__).parameters
)


def _build_session_manager(
    server: Server,
    *,
    security_settings: Any,
    max_request_bytes: int | None = None,
) -> StreamableHTTPSessionManager:
    kwargs: dict[str, Any] = {
        "app": server,
        "stateless": True,
        "json_response": False,
        "security_settings": security_settings,
    }
    if _SESSION_MANAGER_ACCEPTS_BODY_LIMIT:
        kwargs["max_request_body_size"] = _resolve_max_request_bytes(max_request_bytes)
    return StreamableHTTPSessionManager(**kwargs)


def create_mcp_server(
    config_file: str | None = None,
    *,
    host: str = "127.0.0.1",
    server_name: str = "Nomos Council",
    enable_debate: bool = False,
    max_debate_rounds: int = 1,
    max_concurrency: int | None = None,
    max_request_bytes: int | None = None,
    allowed_hosts: Sequence[str] = (),
    allowed_origins: Sequence[str] = (),
    delivery_sink: DeliverySink | None = None,
    allow_unauthenticated_read: bool | None = None,
) -> tuple[Server, StreamableHTTPSessionManager]:
    """Create a low-level MCP Server and stateless StreamableHTTPSessionManager."""
    install_credential_redaction()
    resolved_config = resolve_config_file(config_file)
    server = Server(server_name)
    register_server_handlers(
        server,
        config_file=resolved_config,
        enable_debate=enable_debate,
        max_debate_rounds=max_debate_rounds,
        max_concurrency=max_concurrency,
        on_authorize_output=observe_authorize_output if delivery_sink is not None else None,
        allow_unauthenticated_read=allow_unauthenticated_read,
    )
    if delivery_sink is not None:
        install_handler_observers(server)

    security_settings = build_transport_security_settings(
        host,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    session_manager = _build_session_manager(
        server,
        security_settings=security_settings,
        max_request_bytes=max_request_bytes,
    )
    return server, session_manager


def create_asgi_app(
    config_file: str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 9901,
    server_name: str = "Nomos Council",
    enable_debate: bool = False,
    max_debate_rounds: int = 1,
    max_concurrency: int | None = None,
    max_request_bytes: int | None = None,
    body_read_timeout_seconds: float | None = None,
    allowed_hosts: Sequence[str] = (),
    allowed_origins: Sequence[str] = (),
    delivery_sink: DeliverySink | None = None,
    allow_unauthenticated_read: bool | None = None,
) -> ASGIApp:
    """Build the full Starlette + ASGI security middleware stack for Nomos Council."""
    del port  # Listener bind port is applied by Uvicorn; kept for signature parity.
    resolved_config = resolve_config_file(config_file)
    active_sink = configured_sink() if delivery_sink is None else delivery_sink
    try:
        server, session_manager = create_mcp_server(
            resolved_config,
            host=host,
            server_name=server_name,
            enable_debate=enable_debate,
            max_debate_rounds=max_debate_rounds,
            max_concurrency=max_concurrency,
            max_request_bytes=max_request_bytes,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
            delivery_sink=active_sink,
            allow_unauthenticated_read=resolve_allow_unauthenticated_read(
                allow_unauthenticated_read, default=False
            ),
        )
        security_settings = build_transport_security_settings(
            host,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        )
        asgi_endpoint = StreamableHTTPASGIApp(session_manager)
        session_manager_started = False

        @asynccontextmanager
        async def lifespan(_app: Starlette) -> AsyncIterator[None]:
            nonlocal session_manager_started
            if session_manager_started:
                asgi_endpoint.session_manager = _build_session_manager(
                    server,
                    security_settings=security_settings,
                    max_request_bytes=max_request_bytes,
                )
            session_manager_started = True
            registry = await get_registry(
                resolved_config,
                on_authorize_output=observe_authorize_output if active_sink is not None else None,
            )
            registry.retain_owner()
            try:
                async with asgi_endpoint.session_manager.run():
                    yield
            finally:
                await registry.release_owner()

        async def authenticate(token: str) -> bool:
            registry = await get_registry(
                resolved_config,
                on_authorize_output=observe_authorize_output if active_sink is not None else None,
            )
            async with registry.request_scope():
                service = await registry.get_transport_auth_service()
                if not service.auth_available:
                    raise DependencyUnavailableError("Authentication")
                return await service.authenticate_agent(token) is not None

        async def gateway_auth(request: Request) -> Response:
            return await check_agent_token(bearer_token(request.headers), authenticate)

        async def council_health(_request: Request) -> Response:
            return Response(status_code=204)

        async def executor_bootstrap_key(_request: Request) -> Response:
            registry = await get_registry(
                resolved_config,
                on_authorize_output=observe_authorize_output if active_sink is not None else None,
            )
            async with registry.request_scope():
                service = await registry.get()
                key = service.get_public_key()
            if not key.public_key_hex:
                return Response(status_code=503)
            return JSONResponse(
                {"public_key_hex": key.public_key_hex}, headers={"Cache-Control": "no-store"}
            )

        starlette_app = Starlette(
            routes=[
                Route(
                    "/mcp",
                    endpoint=asgi_endpoint,
                    methods=["POST", "GET", "DELETE"],
                ),
                Route("/health", endpoint=council_health, methods=["GET"]),
                Route("/internal/mcp/auth", endpoint=gateway_auth, methods=["GET"]),
                Route(
                    "/internal/council-public-key", endpoint=executor_bootstrap_key, methods=["GET"]
                ),
                Route("/healthz", endpoint=healthz_endpoint, methods=["GET"]),
                Route(
                    "/debug/tools/list",
                    endpoint=partial(debug_tools_list_endpoint, server_name=server_name),
                    methods=["GET"],
                ),
            ],
            lifespan=lifespan,
        )
        app: ASGIApp = StrictJsonRpcMiddleware(starlette_app)
        app = BodySizeLimitMiddleware(
            app,
            max_request_bytes=max_request_bytes,
            body_read_timeout_seconds=body_read_timeout_seconds,
        )
        app = _RequestSourceMiddleware(app)
        if active_sink is not None:
            app = DeliveryASGI(app, active_sink)
        return MCPAgentAuth(app, authenticate=authenticate, mcp_path="/mcp")
    except BaseException:
        if active_sink is not None:
            try:
                active_sink.close()
            except BaseException:
                logger.error("delivery_trace_startup_cleanup_failed")
        raise
