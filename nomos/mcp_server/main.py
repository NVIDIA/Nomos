# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Uvicorn CLI entrypoint for the native Nomos Council MCP server."""

from __future__ import annotations

import argparse
import ipaddress
import os
from collections.abc import Sequence
from typing import Any

import uvicorn
from starlette.types import ASGIApp

from nomos.config.settings import MCPServerConfig, load_council_catalog
from nomos.mcp_server.app import create_asgi_app, resolve_config_file
from nomos_runtime.tls import ServerTLSConfig, require_strict_listener, strict_transport_profile


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI options for the Nomos Council MCP server."""
    parser = argparse.ArgumentParser(
        prog="nomos-mcp-server",
        description="Run the Nomos Council Streamable-HTTP MCP server.",
    )
    parser.add_argument("--host", default=None, help="Bind host (defaults to config or 127.0.0.1)")
    parser.add_argument(
        "--port", type=int, default=None, help="Bind port (defaults to config or 9901)"
    )
    parser.add_argument(
        "--config",
        "--config-file",
        dest="config_file",
        default=None,
        help="Path to council catalog/config YAML",
    )
    parser.add_argument("--server-name", default=None, help="MCP server display name")
    parser.add_argument(
        "--enable-debate",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable debate rounds when council vote is not unanimous",
    )
    parser.add_argument(
        "--max-debate-rounds",
        type=int,
        default=None,
        help="Maximum debate rounds when debate is enabled",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=None,
        help="Per-tool concurrency cap override (0 = uncapped)",
    )
    parser.add_argument(
        "--max-request-bytes",
        type=int,
        default=None,
        help="Maximum HTTP request body size in bytes",
    )
    parser.add_argument(
        "--body-read-timeout-seconds",
        type=float,
        default=None,
        help="Timeout in seconds for reading HTTP request bodies",
    )
    parser.add_argument(
        "--tls-prefix",
        default="",
        help="Optional <PREFIX>_TLS_* env prefix for inbound TLS/mTLS termination",
    )
    parser.add_argument(
        "--timeout-keep-alive",
        type=int,
        default=5,
        help="Uvicorn HTTP keep-alive timeout in seconds",
    )
    parser.add_argument(
        "--limit-concurrency",
        type=int,
        default=None,
        help="Optional Uvicorn maximum concurrent connections",
    )
    return parser.parse_args(argv)


def _load_server_defaults(config_file: str) -> MCPServerConfig:
    try:
        catalog = load_council_catalog(config_file)
    except FileNotFoundError:
        return MCPServerConfig(host="127.0.0.1")
    return catalog.get(catalog.default_council_id).server


_TLS_ENV_SUFFIXES = (
    "_TLS_ENABLED",
    "_TLS_CERT_FILE",
    "_TLS_KEY_FILE",
    "_TLS_CLIENT_CA_FILE",
    "_TLS_REQUIRE_CLIENT_CERT",
    "_TLS_MINIMUM_VERSION",
)


def _is_loopback_host(host: str) -> bool:
    normalized = host.strip()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    if normalized.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _resolve_tls(tls_prefix: str, *, host: str = "127.0.0.1") -> ServerTLSConfig | None:
    prefix = tls_prefix.strip()
    strict = strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE"))
    if prefix:
        tls = ServerTLSConfig.from_env(prefix)
        require_strict_listener(tls, label=prefix, strict=strict)
        return tls
    if any(os.environ.get(f"COUNCIL_LISTENER{suffix}", "").strip() for suffix in _TLS_ENV_SUFFIXES):
        tls = ServerTLSConfig.from_env("COUNCIL_LISTENER")
        require_strict_listener(tls, label="COUNCIL_LISTENER", strict=strict)
        return tls
    if strict and not _is_loopback_host(host):
        # Preserve loopback listeners behind an mTLS sidecar; fail closed when
        # a strict profile exposes a non-loopback listener without listener TLS.
        require_strict_listener(
            ServerTLSConfig(),
            label="COUNCIL_LISTENER",
            strict=True,
        )
    return None


def build_uvicorn_config(
    app: ASGIApp,
    *,
    host: str,
    port: int,
    tls: ServerTLSConfig | None = None,
    timeout_keep_alive: int = 5,
    limit_concurrency: int | None = None,
) -> uvicorn.Config:
    """Build a Uvicorn Config with standard uvloop/httptools and shared TLS."""
    kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "loop": "auto",
        "http": "auto",
        "server_header": False,
        "timeout_keep_alive": timeout_keep_alive,
    }
    if limit_concurrency is not None:
        kwargs["limit_concurrency"] = limit_concurrency
    if tls is not None and tls.enabled:
        kwargs["ssl_certfile"] = tls.cert_file
        kwargs["ssl_keyfile"] = tls.key_file
    config = uvicorn.Config(app, **kwargs)
    config.load()
    if tls is not None and tls.enabled:
        config.ssl = tls.ssl_context()
    return config


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for launching the Nomos Council MCP server."""
    args = parse_args(argv)
    resolved_config = resolve_config_file(args.config_file)
    server_cfg = _load_server_defaults(resolved_config)

    host = args.host if args.host is not None else server_cfg.host
    port = args.port if args.port is not None else server_cfg.port
    server_name = args.server_name if args.server_name is not None else server_cfg.server_name
    enable_debate = (
        args.enable_debate if args.enable_debate is not None else server_cfg.enable_debate
    )
    max_debate_rounds = (
        args.max_debate_rounds
        if args.max_debate_rounds is not None
        else server_cfg.max_debate_rounds
    )
    max_concurrency = (
        args.max_concurrency if args.max_concurrency is not None else server_cfg.max_concurrency
    )
    max_request_bytes = (
        args.max_request_bytes
        if args.max_request_bytes is not None
        else server_cfg.max_request_bytes
    )
    body_read_timeout_seconds = (
        args.body_read_timeout_seconds
        if args.body_read_timeout_seconds is not None
        else server_cfg.body_read_timeout_seconds
    )

    tls = _resolve_tls(args.tls_prefix, host=host)
    app = create_asgi_app(
        resolved_config,
        host=host,
        port=port,
        server_name=server_name,
        enable_debate=enable_debate,
        max_debate_rounds=max_debate_rounds,
        max_concurrency=max_concurrency,
        max_request_bytes=max_request_bytes,
        body_read_timeout_seconds=body_read_timeout_seconds,
        allowed_hosts=server_cfg.allowed_hosts,
        allowed_origins=server_cfg.allowed_origins,
        allow_unauthenticated_read=server_cfg.allow_unauthenticated_management_read,
    )
    config = build_uvicorn_config(
        app,
        host=host,
        port=port,
        tls=tls,
        timeout_keep_alive=args.timeout_keep_alive,
        limit_concurrency=args.limit_concurrency,
    )
    uvicorn.Server(config).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
