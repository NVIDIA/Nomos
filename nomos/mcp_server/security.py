# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCP transport security, credential redaction, and request-bounds middleware."""

from __future__ import annotations

import hmac
import logging
import math
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

import anyio
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ValidationError
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from nomos.service.schemas import (
    DEFAULT_MCP_BODY_TIMEOUT_S,
    DEFAULT_MCP_MAX_REQUEST_BYTES,
)
from nomos.strict_json import DuplicateJsonMemberError, strict_json_loads

logger = logging.getLogger(__name__)

WORKFLOW_MAX_CONCURRENCY_ENV = "COUNCIL_WORKFLOW_MAX_CONCURRENCY"
MAX_REQUEST_BYTES_ENV = "COUNCIL_MAX_REQUEST_BYTES"
BODY_READ_TIMEOUT_ENV = "COUNCIL_BODY_READ_TIMEOUT_SECONDS"
_DEFAULT_MAX_CONCURRENCY = 8

_SKIP_BODY_METHODS = frozenset({"GET", "DELETE", "OPTIONS", "HEAD"})

_REDACTED = "[redacted]"
_CREDENTIAL_WORDS = (
    r"token|passw|passphrase|secret|credential|authorization|cookie|bearer"
    r"|api[-_]?key|private[-_]?key"
)
_CREDENTIAL_NAME = re.compile(_CREDENTIAL_WORDS, re.IGNORECASE)
_ENVIRONMENT_NAMES = frozenset({"env", "environment", "env_vars"})
# Bound the key-name span around the credential word to prevent quadratic regex
# backtracking on caller-supplied text while still matching keys like X-Api-Key.
_CREDENTIAL_FIELDS = re.compile(
    rf"(?<![\w-])([\w-]{{0,64}}(?:{_CREDENTIAL_WORDS})[\w-]{{0,64}})(['\"]?\s*[:=]\s*)"
    r"(?:(?:bearer|basic|token)\s+)?"
    r"(?:\{[^{}]*\}|\[[^\[\]]*\]|\([^()]*\)|'[^']*'|\"[^\"]*\"|[^\s,}\])]+)",
    re.IGNORECASE,
)
_SCHEME_CREDENTIAL = re.compile(
    r"(?<![\w-])((?i:bearer)|Basic|BASIC)(\s+)(?:'[^']*'|\"[^\"]*\"|[^\s,}\])]+)"
)
_ENV_TEXT = re.compile(
    r"\b(env|environment|env_vars)(['\"]?\s*[:=]\s*)\{(?:[^{}'\"]|'[^']*'|\"[^\"]*\")*\}"
)
_QUOTED_INPUT = re.compile(r"\binput_value=.{0,128}, input_type=")
_URL_PASSWORD = re.compile(r"(://[^/\s:@]{1,256}:)[^@\s/]{1,1024}@")

_REDACTED_LOGGERS: tuple[str, ...] = (
    "mcp",
    "mcp.client",
    "mcp.client.streamable_http",
    "mcp.server",
    "mcp.server.lowlevel",
    "mcp.server.lowlevel.server",
    "mcp.server.streamable_http",
    "mcp.server.streamable_http_manager",
    "sse_starlette",
    "sse_starlette.sse",
    "starlette",
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "nomos",
    "nomos.service",
    "nomos.mcp_server",
)


def ledger_read_authorized(token: str) -> bool:
    expected = os.environ.get("COUNCIL_LEDGER_READ_TOKEN", "")
    if not expected.strip() or not token:
        return False
    try:
        return hmac.compare_digest(token.encode(), expected.encode())
    except UnicodeEncodeError:
        return False


def workflow_max_concurrency() -> int:
    """Return the per-tool concurrency cap (0 removes the semaphore cap)."""
    raw = os.environ.get(WORKFLOW_MAX_CONCURRENCY_ENV, "").strip()
    if not raw:
        return _DEFAULT_MAX_CONCURRENCY
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not an integer; using %d",
            WORKFLOW_MAX_CONCURRENCY_ENV,
            raw,
            _DEFAULT_MAX_CONCURRENCY,
        )
        return _DEFAULT_MAX_CONCURRENCY
    return max(0, value)


def _resolve_max_request_bytes(override: int | None) -> int:
    if override is not None:
        if override <= 0:
            raise ValueError("max_request_bytes must be positive")
        return override
    raw = os.environ.get(MAX_REQUEST_BYTES_ENV, "").strip()
    if not raw:
        return DEFAULT_MCP_MAX_REQUEST_BYTES
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not an integer; using %d",
            MAX_REQUEST_BYTES_ENV,
            raw,
            DEFAULT_MCP_MAX_REQUEST_BYTES,
        )
        return DEFAULT_MCP_MAX_REQUEST_BYTES
    if value <= 0:
        logger.warning(
            "%s=%r must be positive; using %d",
            MAX_REQUEST_BYTES_ENV,
            raw,
            DEFAULT_MCP_MAX_REQUEST_BYTES,
        )
        return DEFAULT_MCP_MAX_REQUEST_BYTES
    return value


def _resolve_body_read_timeout(override: float | None) -> float:
    if override is not None:
        if not math.isfinite(override) or override <= 0.0:
            raise ValueError("body_read_timeout_seconds must be finite and positive")
        return float(override)
    raw = os.environ.get(BODY_READ_TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_MCP_BODY_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not a float; using %.1f",
            BODY_READ_TIMEOUT_ENV,
            raw,
            DEFAULT_MCP_BODY_TIMEOUT_S,
        )
        return DEFAULT_MCP_BODY_TIMEOUT_S
    if not math.isfinite(value) or value <= 0.0:
        logger.warning(
            "%s=%r must be finite and positive; using %.1f",
            BODY_READ_TIMEOUT_ENV,
            raw,
            DEFAULT_MCP_BODY_TIMEOUT_S,
        )
        return DEFAULT_MCP_BODY_TIMEOUT_S
    return value


def _redact_structure(value: Any) -> Any:
    """Copy of a tool input with credential fields and the whole environment masked."""
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if isinstance(value, Mapping):
        redacted: dict[Any, Any] = {}
        named = value.get("name")
        mask_value = isinstance(named, str) and _CREDENTIAL_NAME.search(named) is not None
        for key, item in value.items():
            name = str(key)
            if (
                name.lower() in _ENVIRONMENT_NAMES
                or _CREDENTIAL_NAME.search(name)
                or (mask_value and name == "value")
            ):
                redacted[key] = _REDACTED
            else:
                redacted[key] = _redact_structure(item)
        return redacted
    if isinstance(value, list):
        return [_redact_structure(item) for item in value]
    return value


def _redact_text(message: str) -> str:
    message = _ENV_TEXT.sub(lambda m: f"{m.group(1)}{m.group(2)}'{_REDACTED}'", message)
    message = _URL_PASSWORD.sub(lambda m: f"{m.group(1)}{_REDACTED}@", message)
    message = _QUOTED_INPUT.sub(f"input_value='{_REDACTED}', input_type=", message)
    message = _CREDENTIAL_FIELDS.sub(lambda m: f"{m.group(1)}{m.group(2)}'{_REDACTED}'", message)
    return _SCHEME_CREDENTIAL.sub(lambda m: f"{m.group(1)}{m.group(2)}'{_REDACTED}'", message)


def redact_validation_error(exc: Exception) -> str:
    """Format an exception or Pydantic ValidationError without leaking input secrets."""
    if isinstance(exc, ValidationError):
        lines = [f"{exc.error_count()} validation error(s) for {exc.title}"]
        for err in exc.errors(include_input=False, include_url=False):
            loc = ".".join(str(part) for part in err.get("loc", ()))
            msg = err.get("msg", "")
            err_type = err.get("type", "")
            prefix = f"{loc}: " if loc else ""
            suffix = f" [type={err_type}]" if err_type else ""
            lines.append(f"  {prefix}{msg}{suffix}")
        return _redact_text("\n".join(lines))
    return _redact_text(str(exc))


class RedactCredentials(logging.Filter):
    """Mask credentials and drop tracebacks in MCP/HTTP/Nomos log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.args, tuple):
                record.args = tuple(_redact_structure(arg) for arg in record.args)
            elif isinstance(record.args, Mapping):
                record.args = _redact_structure(record.args)
            message = record.getMessage()
            redacted = _redact_text(message)
            if redacted != message:
                record.msg, record.args = redacted, ()
        except Exception:
            record.msg, record.args = "[log record withheld: redaction failed]", ()
        # Tracebacks can quote rejected Pydantic/tool inputs; drop them before formatting.
        record.exc_info, record.exc_text = None, None
        return True


_REDACT_ROOT_NAMES = frozenset({"mcp", "sse_starlette", "starlette", "uvicorn", "nomos"})
_RECORD_REDACTOR = RedactCredentials()


def install_credential_redaction() -> None:
    """Attach RedactCredentials idempotently to MCP, HTTP, Nomos loggers and child records."""
    for name in _REDACTED_LOGGERS:
        target = logging.getLogger(name)
        if not any(isinstance(f, RedactCredentials) for f in target.filters):
            target.addFilter(RedactCredentials())
    current_factory = logging.getLogRecordFactory()
    if not getattr(current_factory, "_nomos_credential_redacting_factory", False):

        def _redacting_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            record = current_factory(*args, **kwargs)
            if record.name.split(".", 1)[0] in _REDACT_ROOT_NAMES:
                _RECORD_REDACTOR.filter(record)
            return record

        _redacting_record_factory._nomos_credential_redacting_factory = True  # type: ignore[attr-defined]
        logging.setLogRecordFactory(_redacting_record_factory)


def build_transport_security_settings(
    host: str,
    *,
    allowed_hosts: Sequence[str] = (),
    allowed_origins: Sequence[str] = (),
) -> TransportSecuritySettings:
    """Build DNS-rebinding protection settings matching loopback vs wildcard bind."""
    normalized_host = host.strip().lower()
    hosts = [h for h in allowed_hosts if h]
    origins = [o for o in allowed_origins if o]
    is_loopback = normalized_host in {"127.0.0.1", "localhost", "::1", "[::1]"}
    if not is_loopback and not hosts and origins:
        raise ValueError(
            "allowed_origins requires non-empty allowed_hosts when binding to a "
            "non-loopback host; DNS-rebinding protection cannot enforce allowed_origins "
            "without allowed_hosts"
        )
    if is_loopback or hosts:
        default_origins = (
            ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"] if is_loopback else []
        )
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts or ["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=origins or default_origins,
        )
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
        allowed_hosts=[],
        allowed_origins=origins,
    )


async def _send_jsonrpc_error(
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    status_code: int,
    code: int,
    message: str,
) -> None:
    response = JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": code, "message": message},
        },
        status_code=status_code,
    )
    await response(scope, receive, send)


def _replay_receive(body: bytes, orig_receive: Receive) -> Receive:
    """Yield a buffered HTTP body once, then delegate (preserving http.disconnect)."""
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return dict(await orig_receive())

    return receive


class BodySizeLimitMiddleware:
    """Pure ASGI middleware bounding request body bytes and body-read duration."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_request_bytes: int | None = None,
        body_read_timeout_seconds: float | None = None,
    ) -> None:
        self.app = app
        self.max_request_bytes = _resolve_max_request_bytes(max_request_bytes)
        self.body_read_timeout_seconds = _resolve_body_read_timeout(body_read_timeout_seconds)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "")).upper()
        if method in _SKIP_BODY_METHODS:
            await self.app(scope, receive, send)
            return

        content_lengths = [v for k, v in scope.get("headers", ()) if k.lower() == b"content-length"]
        if len(content_lengths) > 1:
            await _send_jsonrpc_error(
                scope,
                receive,
                send,
                status_code=400,
                code=-32600,
                message="Invalid Content-Length header",
            )
            return
        if content_lengths:
            try:
                declared_length = int(content_lengths[0].decode("ascii").strip())
            except (UnicodeDecodeError, ValueError):
                declared_length = -1
            if declared_length < 0:
                await _send_jsonrpc_error(
                    scope,
                    receive,
                    send,
                    status_code=400,
                    code=-32600,
                    message="Invalid Content-Length header",
                )
                return
            if declared_length > self.max_request_bytes:
                await _send_jsonrpc_error(
                    scope,
                    receive,
                    send,
                    status_code=413,
                    code=-32600,
                    message=f"Request body exceeds maximum size of {self.max_request_bytes} bytes",
                )
                return

        chunks: list[bytes] = []
        total_bytes = 0
        too_large = False
        disconnected = False

        try:
            with anyio.fail_after(self.body_read_timeout_seconds):
                while True:
                    message = await receive()
                    msg_type = message.get("type")
                    if msg_type == "http.disconnect":
                        disconnected = True
                        break
                    if msg_type != "http.request":
                        continue
                    chunk = message.get("body", b"")
                    if chunk:
                        total_bytes += len(chunk)
                        if total_bytes > self.max_request_bytes:
                            too_large = True
                            break
                        chunks.append(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            await _send_jsonrpc_error(
                scope,
                receive,
                send,
                status_code=408,
                code=-32000,
                message="Request body read timed out",
            )
            return

        if too_large:
            await _send_jsonrpc_error(
                scope,
                receive,
                send,
                status_code=413,
                code=-32600,
                message=f"Request body exceeds maximum size of {self.max_request_bytes} bytes",
            )
            return

        if disconnected:
            return

        await self.app(scope, _replay_receive(b"".join(chunks), receive), send)


class StrictJsonRpcMiddleware:
    """Pure ASGI middleware rejecting duplicate JSON object members on POST JSON-RPC."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        if str(scope.get("method", "")).upper() != "POST":
            await self.app(scope, receive, send)
            return

        content_type = ""
        for key, value in scope.get("headers", ()):
            if key.lower() == b"content-type":
                content_type = value.decode("latin-1").strip().lower()
                break

        if not content_type.startswith("application/json"):
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []
        disconnected = False
        while True:
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "http.disconnect":
                disconnected = True
                break
            if msg_type != "http.request":
                continue
            chunk = message.get("body", b"")
            if chunk:
                chunks.append(chunk)
            if not message.get("more_body", False):
                break

        if disconnected:
            return

        body = b"".join(chunks)
        if body:
            try:
                strict_json_loads(body)
            except DuplicateJsonMemberError:
                await _send_jsonrpc_error(
                    scope,
                    receive,
                    send,
                    status_code=400,
                    code=-32700,
                    message="Parse error: duplicate JSON object member",
                )
                return
            except (ValueError, UnicodeDecodeError, RecursionError):
                # Preserve the downstream transport's normal malformed-JSON error handling.
                pass

        await self.app(scope, _replay_receive(body, receive), send)
