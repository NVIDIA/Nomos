# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stateless MCP front-end worker for the Nomos council.

NAT's default MCP worker serves streamable-HTTP in *stateful* mode: every
replica keeps MCP sessions in process memory keyed by ``mcp-session-id``
(``StreamableHTTPSessionManager._server_instances``). Behind a round-robin
Service with more than one replica that breaks: a follow-up request whose
session was created on pod A round-robins to pod B, which has no record of it,
and the transport returns 404 before any council code runs.

The council's tools are fully independent per call — each review is atomic and
durable state lives in Postgres/redis, not in the MCP session — so the
transport-level session is pure overhead. This worker flips the FastMCP
transport to stateless (a fresh transport per request, ``mcp_session_id=None``,
no session pinning), so any replica can serve any request and the council scales
horizontally with no session affinity.

Wired via the MCP front-end ``runner_class`` in the NAT workflow config:

    general:
      front_end:
        _type: mcp
        runner_class: nomos.nat.stateless_worker.StatelessMCPWorker
"""

import logging
import os
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import nat.plugins.mcp.server.front_end_plugin_worker as _nat_mcp_worker
from mcp.server.fastmcp import FastMCP
from nat.plugins.mcp.server.front_end_plugin_worker import MCPFrontEndPluginWorker
from nat.runtime.session import SessionManager
from pydantic import BaseModel
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from nomos.nat.telemetry_sink import request_source

if TYPE_CHECKING:
    from nomos.nat.delivery_trace import DeliverySink

logger = logging.getLogger(__name__)

WORKFLOW_MAX_CONCURRENCY_ENV = "COUNCIL_WORKFLOW_MAX_CONCURRENCY"
_NAT_DEFAULT_MAX_CONCURRENCY = 8


class _RequestSourceMiddleware:
    """Keep the client category local to this HTTP request and its review tasks."""

    def __init__(self, app: ASGIApp):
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


def workflow_max_concurrency() -> int:
    """Concurrent executions NAT allows per MCP tool, per process.

    NAT gives every MCP tool its own SessionManager with ``max_concurrency=8``
    and exposes no setting for it. Under load that default, not the LLM
    limiter, is what queues requests: 8 reviews in progress per replica however
    many arrive. ``COUNCIL_WORKFLOW_MAX_CONCURRENCY`` sizes it; 0 removes the
    cap and leaves admission to the LLM limiter and its overload shedding. An
    unset, empty or malformed value keeps NAT's default.
    """
    raw = os.environ.get(WORKFLOW_MAX_CONCURRENCY_ENV, "").strip()
    if not raw:
        return _NAT_DEFAULT_MAX_CONCURRENCY
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not an integer; using %d",
            WORKFLOW_MAX_CONCURRENCY_ENV,
            raw,
            _NAT_DEFAULT_MAX_CONCURRENCY,
        )
        return _NAT_DEFAULT_MAX_CONCURRENCY
    return max(0, value)


_REDACTED = "[redacted]"
_CREDENTIAL_WORDS = (
    r"token|passw|passphrase|secret|credential|authorization|cookie|bearer"
    r"|api[-_]?key|private[-_]?key"
)
_CREDENTIAL_NAME = re.compile(_CREDENTIAL_WORDS, re.IGNORECASE)
_ENVIRONMENT_NAMES = frozenset({"env", "environment", "env_vars"})
# name=value, 'name': value and "name": value, for any name containing a
# credential word (API_KEY, GITHUB_TOKEN, auth_token, db_password, X-Api-Key).
# The name is length-bounded: an unbounded \w* around the alternation
# backtracks quadratically on a long run of word characters, and this runs on
# the event loop over caller-supplied text. A bracketed value is masked whole.
# A header value names its scheme first (Authorization: Bearer <credential>);
# the scheme word is taken with the value, or only the word would be masked.
_CREDENTIAL_FIELDS = re.compile(
    rf"(?<![\w-])([\w-]{{0,64}}(?:{_CREDENTIAL_WORDS})[\w-]{{0,64}})(['\"]?\s*[:=]\s*)"
    r"(?:(?:bearer|basic|token)\s+)?"
    r"(?:\{[^{}]*\}|\[[^\[\]]*\]|\([^()]*\)|'[^']*'|\"[^\"]*\"|[^\s,}\])]+)",
    re.IGNORECASE,
)
# A scheme word and its credential with no field name in front. "basic" in
# lower case is an ordinary word, so only the spellings a header uses count.
_SCHEME_CREDENTIAL = re.compile(
    r"(?<![\w-])((?i:bearer)|Basic|BASIC)(\s+)(?:'[^']*'|\"[^\"]*\"|[^\s,}\])]+)"
)
# The environment a command would run with is treated as secret as a whole.
_ENV_TEXT = re.compile(
    r"\b(env|environment|env_vars)(['\"]?\s*[:=]\s*)\{(?:[^{}'\"]|'[^']*'|\"[^\"]*\")*\}"
)
# A validation error quotes the input it rejected, shortened, between these
# two markers, with the field name on another line. The last end marker on the
# line is the real one; the quoted input may contain one of its own.
_QUOTED_INPUT = re.compile(r"\binput_value=.{0,128}, input_type=")
# user:password@ in a URL.
_URL_PASSWORD = re.compile(r"(://[^/\s:@]{1,256}:)[^@\s/]{1,1024}@")


def _redact_structure(value: Any) -> Any:
    """Copy of a tool input with credential fields and the whole environment masked."""
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if isinstance(value, Mapping):
        redacted: dict[Any, Any] = {}
        # {"name": "API_KEY", "value": ...} pairs carry the name beside the value.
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


class RedactCredentials(logging.Filter):
    """Mask credentials in log messages.

    When a tool call fails, NAT logs the function input verbatim. For council
    tools that includes the caller's ``auth_token`` and, for authorize, the
    ``env`` the command would run with. A structured input (model or mapping)
    is masked field by field before it is formatted; that is the path NAT
    takes and the one to rely on. Text that is already a string is masked by
    pattern, which is best effort: it cannot tell where an unquoted value ends.
    A traceback attached to the record is dropped rather than masked.
    """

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
            # A filter that raises would replace the tool's own error in the
            # caller, and passing the record through could log what it failed
            # to mask. Withhold the text instead.
            record.msg, record.args = "[log record withheld: redaction failed]", ()
        # A handler renders the traceback after filters have run, from the
        # exception itself, and an exception can quote the input it rejected.
        # No pattern is relied on for that text: the traceback is not logged.
        record.exc_info, record.exc_text = None, None
        return True


def install_credential_redaction() -> None:
    """Attach the filter to the NAT loggers that echo tool input on failure."""
    for name in ("nat.builder.function", "nat.runtime.runner"):
        target = logging.getLogger(name)
        if not any(isinstance(f, RedactCredentials) for f in target.filters):
            target.addFilter(RedactCredentials())


class _SizedSessionManager(SessionManager):
    """SessionManager whose per-tool concurrency comes from the environment."""

    @classmethod
    async def create(cls, *args, **kwargs):
        kwargs.setdefault("max_concurrency", workflow_max_concurrency())
        return await super().create(*args, **kwargs)


class StatelessMCPWorker(MCPFrontEndPluginWorker):
    """Default NAT MCP worker, but serving streamable-HTTP statelessly."""

    def _council_catalog(self) -> str:
        """Use the same catalog for HTTP admission and the configured Council tools."""
        from nomos.nat.registry import council_catalog_path

        catalogs = {
            council_catalog_path(reference)
            for tool in (*self.full_config.functions.values(), self.full_config.workflow)
            if (reference := getattr(tool, "council_config_file", None))
        }
        if len(catalogs) > 1:
            raise ValueError("Council MCP tools and workflow must use the same council_config_file")
        if catalogs:
            return str(catalogs.pop())
        return os.environ.get("COUNCIL_CATALOG_PATH") or "configs/local_council_catalog.yaml"

    def _close_delivery_sink(self) -> None:
        sink = getattr(self, "_delivery_sink", None)
        self._delivery_sink: DeliverySink | None = None
        if sink is not None:
            try:
                # Startup failure only: close joins at most two seconds and
                # never queues behind the application's default executor.
                sink.close()
            except BaseException:
                logger.error("delivery_trace_startup_cleanup_failed")

    async def add_routes(self, mcp: FastMCP, builder) -> None:
        try:
            # NAT builds one SessionManager per tool through this module seam.
            install_credential_redaction()
            _nat_mcp_worker.SessionManager = _SizedSessionManager
            logger.info("workflow max_concurrency per tool: %d", workflow_max_concurrency())
            await super().add_routes(mcp, builder)
            if getattr(self, "_delivery_sink", None) is not None:
                from nomos.nat.delivery_trace import install_handler_observers

                install_handler_observers(mcp)
        except BaseException:
            self._close_delivery_sink()
            raise

    async def create_mcp_server(self) -> FastMCP:
        catalog = self._council_catalog()
        mcp: FastMCP = await super().create_mcp_server()
        # Read by FastMCP.streamable_http_app() when the transport is built
        # (after create_mcp_server + add_routes), so mutating it here takes
        # effect. json_response is left False so responses stay SSE and the
        # monitor's stream parsing is unaffected.
        mcp.settings.stateless_http = True
        from nomos.nat.delivery_trace import DeliveryASGI, configured_sink

        self._delivery_sink = configured_sink()
        from nomos.nat.mcp_auth import MCPAgentAuth, bearer_token, check_agent_token
        from nomos.nat.registry import get_registry, request_scope

        async def authenticate(token: str) -> bool:
            registry = await get_registry(catalog)
            async with request_scope():
                service = await registry.get()
                return await service.authenticate_agent(token) is not None

        @mcp.custom_route("/health", methods=["GET"])
        async def council_health(_request: Request) -> Response:
            """Report that the Council HTTP process can serve requests."""
            return Response(status_code=204)

        @mcp.custom_route("/internal/mcp/auth", methods=["GET"])
        async def gateway_auth(request: Request):
            return await check_agent_token(bearer_token(request.headers), authenticate)

        @mcp.custom_route("/internal/council-public-key", methods=["GET"])
        async def executor_bootstrap_key(_request: Request) -> Response:
            """Publish only the verification key for executor startup before agent provisioning."""
            registry = await get_registry(catalog)
            async with request_scope():
                service = await registry.get()
                key = service.get_public_key()
            if not key.public_key_hex:
                return Response(status_code=503)
            return JSONResponse({"public_key_hex": key.public_key_hex})

        app_factory = mcp.streamable_http_app

        def configured_app():
            try:
                app = app_factory()
                if self._delivery_sink is not None:
                    app.add_middleware(DeliveryASGI, sink=self._delivery_sink)
                app.add_middleware(_RequestSourceMiddleware)
                app.add_middleware(
                    MCPAgentAuth,
                    authenticate=authenticate,
                    mcp_path=mcp.settings.streamable_http_path,
                )
                return app
            except BaseException:
                self._close_delivery_sink()
                raise

        mcp.streamable_http_app = configured_app  # type: ignore[method-assign]
        return mcp
