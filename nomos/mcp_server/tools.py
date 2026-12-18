# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Declarative MCP tool registry and low-level Server dispatch for Nomos Council."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from mcp import types
from mcp.server.lowlevel import Server
from pydantic import BaseModel, ValidationError

from nomos.mcp_server.security import redact_validation_error, workflow_max_concurrency
from nomos.service.errors import DependencyUnavailableError
from nomos.service.management import (
    CatalogManagementService,
    authorize_management_call,
    resolve_allow_unauthenticated_read,
)
from nomos.service.registry import CouncilRegistry, get_registry
from nomos.service.schemas import (
    API_VERSION_V2,
    AuthorizeInput,
    AuthorizeOutput,
    CouncilCatalogValidateInput,
    CouncilCreateInput,
    CouncilListInput,
    CouncilPutProfileInput,
    CouncilRuntimeReadinessInput,
    CouncilRuntimeReadinessOutput,
    CouncilSetEnabledInput,
    CouncilShowInput,
    IntentStatusInput,
    LedgerEntryInput,
    LedgerEntryOutput,
    LedgerPageInput,
    LedgerPageOutput,
    PendingApprovalsInput,
    PendingApprovalsOutput,
    ProposeIntentInput,
    ProposeIntentOutput,
    PublicKeyInput,
    PublicKeyOutput,
    WritStatusInput,
)
from nomos.service.workflow_runtime import drain

logger = logging.getLogger(__name__)

_WRAPPED_RESULT_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"result": {"type": "string", "title": "Result"}},
    "required": ["result"],
    "title": "_WrappedResult",
}


@dataclass(frozen=True)
class _ToolContext:
    """Per-server configuration and callbacks bound at handler registration."""

    config_file: str
    enable_debate: bool
    max_debate_rounds: int
    on_authorize_output: Callable[[AuthorizeOutput], None] | None
    allow_unauthenticated_read: bool | None = None


ToolHandler = Callable[[_ToolContext, Any, "ToolSpec", CouncilRegistry | None], Awaitable[str]]


@dataclass(frozen=True)
class ToolSpec:
    """Declarative specification for one exposed council_* MCP tool."""

    name: str
    description: str
    input_model: type[BaseModel]
    handler: ToolHandler
    is_workflow: bool = True
    require_explicit: bool = False
    uses_runtime: bool = True


async def _read_in_thread(function: Callable[..., Any], *args: Any) -> Any:
    """Keep the request scope active until a blocking read completes, even on cancel."""
    return await drain(asyncio.create_task(asyncio.to_thread(function, *args)))


async def _handle_propose(
    ctx: _ToolContext,
    input_data: ProposeIntentInput,
    spec: ToolSpec,
    registry: CouncilRegistry | None,
) -> str:
    assert registry is not None
    try:
        service, normalized = await registry.service_for_propose(
            input_data,
            require_explicit=spec.require_explicit,
        )
    except ValueError as exc:
        if not spec.require_explicit:
            raise
        return ProposeIntentOutput(
            api_version=API_VERSION_V2,
            council_id=input_data.council_id,
            success=False,
            error=str(exc),
            error_code="invalid_request",
            request_id=uuid4().hex,
            correlation_id=input_data.correlation_id,
        ).model_dump_json()
    result = await service.propose_intent(
        normalized,
        enable_debate=ctx.enable_debate,
        max_debate_rounds=ctx.max_debate_rounds,
    )
    return result.model_dump_json()


async def _handle_authorize(
    ctx: _ToolContext,
    input_data: AuthorizeInput,
    spec: ToolSpec,
    registry: CouncilRegistry | None,
) -> str:
    assert registry is not None
    try:
        service, normalized = await registry.service_for_authorize(
            input_data,
            require_explicit=spec.require_explicit,
        )
    except ValueError as exc:
        if not spec.require_explicit:
            raise
        return AuthorizeOutput(
            api_version=API_VERSION_V2,
            council_id=input_data.council_id,
            status="error",
            error=str(exc),
            error_code="invalid_request",
            request_id=uuid4().hex,
            correlation_id=input_data.correlation_id,
        ).model_dump_json()
    result = await service.authorize(
        normalized,
        enable_debate=ctx.enable_debate,
        max_debate_rounds=ctx.max_debate_rounds,
    )
    return result.model_dump_json()


async def _handle_check_status(
    ctx: _ToolContext,
    input_data: IntentStatusInput,
    spec: ToolSpec,
    registry: CouncilRegistry | None,
) -> str:
    assert registry is not None
    service = await registry.get(input_data.council_id)
    result = await service.read_intent_status(input_data)
    return result.model_dump_json()


async def _handle_pending_approvals(
    ctx: _ToolContext,
    input_data: PendingApprovalsInput,
    spec: ToolSpec,
    registry: CouncilRegistry | None,
) -> str:
    assert registry is not None
    try:
        service = await registry.get(input_data.council_id)
    except ValueError as exc:
        return PendingApprovalsOutput(
            council_id=input_data.council_id,
            error=str(exc),
        ).model_dump_json()
    result = await service.read_pending_approvals()
    return result.model_dump_json()


async def _handle_get_public_key(
    ctx: _ToolContext,
    input_data: PublicKeyInput,
    spec: ToolSpec,
    registry: CouncilRegistry | None,
) -> str:
    assert registry is not None
    try:
        service = await registry.get(input_data.council_id)
    except ValueError as exc:
        return PublicKeyOutput(
            council_id=input_data.council_id,
            error=str(exc),
        ).model_dump_json()
    result = service.get_public_key()
    return result.model_dump_json()


async def _handle_ledger_page(
    ctx: _ToolContext,
    input_data: LedgerPageInput,
    spec: ToolSpec,
    registry: CouncilRegistry | None,
) -> str:
    assert registry is not None
    try:
        service = await registry.get(input_data.council_id)
    except ValueError as exc:
        return LedgerPageOutput(
            council_id=input_data.council_id,
            error=str(exc),
        ).model_dump_json()
    error = await service.ledger_read_error(input_data.auth_token)
    if error:
        return LedgerPageOutput(error=error).model_dump_json()
    page = await _read_in_thread(service.get_ledger_page, input_data)
    return str(page.model_dump_json())


async def _handle_ledger_get(
    ctx: _ToolContext,
    input_data: LedgerEntryInput,
    spec: ToolSpec,
    registry: CouncilRegistry | None,
) -> str:
    assert registry is not None
    try:
        service = await registry.get(input_data.council_id)
    except ValueError as exc:
        return LedgerEntryOutput(
            council_id=input_data.council_id,
            error=str(exc),
        ).model_dump_json()
    error = await service.ledger_read_error(input_data.auth_token)
    if error:
        return LedgerEntryOutput(error=error).model_dump_json()
    entry = await _read_in_thread(service.get_ledger_entry, input_data)
    return str(entry.model_dump_json())


async def _handle_check_writ_status(
    ctx: _ToolContext,
    input_data: WritStatusInput,
    spec: ToolSpec,
    registry: CouncilRegistry | None,
) -> str:
    assert registry is not None
    service = await registry.get(input_data.council_id)
    result = await service.check_writ_status(input_data)
    return result.model_dump_json()


def _make_management_handler(method_name: str) -> ToolHandler:
    async def _handle_management(
        ctx: _ToolContext,
        input_data: BaseModel,
        spec: ToolSpec,
        registry: CouncilRegistry | None,
    ) -> str:
        def _run() -> str:
            mgmt = CatalogManagementService(
                ctx.config_file,
                allow_unauthenticated_read=ctx.allow_unauthenticated_read,
            )
            method = getattr(mgmt, method_name)
            return str(method(input_data).model_dump_json())

        return str(await _read_in_thread(_run))

    return _handle_management


async def _handle_runtime_readiness(
    ctx: _ToolContext,
    input_data: CouncilRuntimeReadinessInput,
    spec: ToolSpec,
    registry: CouncilRegistry | None,
) -> str:
    # Open catalog reads permit observation, not repeated store initialization.
    token_error = authorize_management_call(
        input_data.management_token,
        mutating=False,
        allow_unauthenticated_read=False,
    )
    if token_error and not resolve_allow_unauthenticated_read(ctx.allow_unauthenticated_read):
        return CouncilRuntimeReadinessOutput(
            success=False, council_id=input_data.council_id, error=token_error
        ).model_dump_json()
    registry = await get_registry(ctx.config_file, on_authorize_output=ctx.on_authorize_output)
    async with registry.request_scope():
        try:
            service = await registry.get(
                input_data.council_id, purpose="readiness" if token_error else "managed_readiness"
            )
        except (ValueError, DependencyUnavailableError):
            return CouncilRuntimeReadinessOutput(
                success=False,
                council_id=input_data.council_id,
                error="Selected Council is unavailable",
            ).model_dump_json()
        return CouncilRuntimeReadinessOutput(
            success=True,
            council_id=service.council_id,
            loaded_runtime_identity=service.loaded_runtime_identity,
        ).model_dump_json()


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="council_propose_intent",
        description="Propose an intent for council evaluation. Council members review and vote.",
        input_model=ProposeIntentInput,
        handler=_handle_propose,
        is_workflow=True,
    ),
    ToolSpec(
        name="council_v1_propose_intent",
        description="Explicit v1 alias for proposing an intent.",
        input_model=ProposeIntentInput,
        handler=_handle_propose,
    ),
    ToolSpec(
        name="council_v2_propose_intent",
        description="Propose an intent to an explicitly selected v2 council.",
        input_model=ProposeIntentInput,
        handler=_handle_propose,
        require_explicit=True,
    ),
    ToolSpec(
        name="council_check_status",
        description="Check an intent owned by the authenticated Council member.",
        input_model=IntentStatusInput,
        handler=_handle_check_status,
    ),
    ToolSpec(
        name="council_pending_approvals",
        description="List pending intents owned by the authenticated Council member.",
        input_model=PendingApprovalsInput,
        handler=_handle_pending_approvals,
    ),
    ToolSpec(
        name="council_get_public_key",
        description="Retrieve the council's Ed25519 public key for writ verification.",
        input_model=PublicKeyInput,
        handler=_handle_get_public_key,
    ),
    ToolSpec(
        name="council_ledger_page",
        description="Read a page of signed ledger entries (newest first) for audit/monitoring.",
        input_model=LedgerPageInput,
        handler=_handle_ledger_page,
    ),
    ToolSpec(
        name="council_ledger_get",
        description="Read one signed ledger entry by sequence number.",
        input_model=LedgerEntryInput,
        handler=_handle_ledger_get,
    ),
    ToolSpec(
        name="council_list_councils",
        description="List dynamic council profiles known to this MCP service.",
        input_model=CouncilListInput,
        handler=_make_management_handler("list_councils"),
        uses_runtime=False,
    ),
    ToolSpec(
        name="council_show_council",
        description="Show one dynamic council profile known to this MCP service.",
        input_model=CouncilShowInput,
        handler=_make_management_handler("show_council"),
        uses_runtime=False,
    ),
    ToolSpec(
        name="council_runtime_readiness",
        description="Select a Council and report the source and configuration it loaded.",
        input_model=CouncilRuntimeReadinessInput,
        handler=_handle_runtime_readiness,
        uses_runtime=False,
    ),
    ToolSpec(
        name="council_create_council",
        description="Create a dynamic council profile from a server-side template.",
        input_model=CouncilCreateInput,
        handler=_make_management_handler("create_council"),
        uses_runtime=False,
    ),
    ToolSpec(
        name="council_put_council_profile",
        description="Create or replace a dynamic council profile from structured MCP input.",
        input_model=CouncilPutProfileInput,
        handler=_make_management_handler("put_council_profile"),
        uses_runtime=False,
    ),
    ToolSpec(
        name="council_set_council_enabled",
        description="Enable or disable a dynamic council profile.",
        input_model=CouncilSetEnabledInput,
        handler=_make_management_handler("set_council_enabled"),
        uses_runtime=False,
    ),
    ToolSpec(
        name="council_validate_catalog",
        description="Validate the Council catalog and profiles. Requires a management token.",
        input_model=CouncilCatalogValidateInput,
        handler=_make_management_handler("validate_catalog"),
        uses_runtime=False,
    ),
    ToolSpec(
        name="council_authorize",
        description="Authenticate, evaluate, and mint a Writ of Execution if approved.",
        input_model=AuthorizeInput,
        handler=_handle_authorize,
    ),
    ToolSpec(
        name="council_v1_authorize",
        description="Explicit v1 alias for council authorization.",
        input_model=AuthorizeInput,
        handler=_handle_authorize,
    ),
    ToolSpec(
        name="council_v2_authorize",
        description="Authorize through an explicitly selected v2 council.",
        input_model=AuthorizeInput,
        handler=_handle_authorize,
        require_explicit=True,
    ),
    ToolSpec(
        name="council_check_writ_status",
        description="Check the status of a previously issued Writ of Execution.",
        input_model=WritStatusInput,
        handler=_handle_check_writ_status,
    ),
)

_TOOL_SPEC_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}


def _public_input_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Build the advertised MCP inputSchema matching NAT 1.9.0's public contract."""
    schema = model.model_json_schema()
    # NAT rebuilds wrapper argument schemas without top-level `oneOf` or model
    # docstring `description`; keep domain constraints enforced server-side.
    schema.pop("oneOf", None)
    schema.pop("description", None)
    return schema


_CACHED_DEFAULT_TOOLS: tuple[types.Tool, ...] | None = None


def list_tool_metadata(specs: Sequence[ToolSpec] = TOOL_SPECS) -> list[types.Tool]:
    """Return MCP Tool definitions preserving legacy inputSchema and wrapped outputSchema."""
    global _CACHED_DEFAULT_TOOLS
    if specs is TOOL_SPECS:
        if _CACHED_DEFAULT_TOOLS is None:
            _CACHED_DEFAULT_TOOLS = tuple(
                types.Tool(
                    name=spec.name,
                    description=spec.description,
                    inputSchema=_public_input_schema(spec.input_model),
                    outputSchema=_WRAPPED_RESULT_OUTPUT_SCHEMA,
                )
                for spec in TOOL_SPECS
            )
        return list(_CACHED_DEFAULT_TOOLS)
    return [
        types.Tool(
            name=spec.name,
            description=spec.description,
            inputSchema=_public_input_schema(spec.input_model),
            outputSchema=_WRAPPED_RESULT_OUTPUT_SCHEMA,
        )
        for spec in specs
    ]


def register_server_handlers(
    server: Server,
    *,
    config_file: str,
    enable_debate: bool = False,
    max_debate_rounds: int = 1,
    max_concurrency: int | None = None,
    on_authorize_output: Callable[[AuthorizeOutput], None] | None = None,
    allow_unauthenticated_read: bool | None = None,
) -> None:
    """Register list_tools and call_tool handlers on a lowlevel MCP Server."""
    ctx = _ToolContext(
        config_file=config_file,
        enable_debate=enable_debate,
        max_debate_rounds=max_debate_rounds,
        on_authorize_output=on_authorize_output,
        allow_unauthenticated_read=allow_unauthenticated_read,
    )
    effective_limit = (
        workflow_max_concurrency() if max_concurrency is None else max(0, max_concurrency)
    )
    semaphores: dict[str, asyncio.Semaphore] = (
        {spec.name: asyncio.Semaphore(effective_limit) for spec in TOOL_SPECS}
        if effective_limit > 0
        else {}
    )

    @server.list_tools()
    async def handle_list_tools() -> list[types.Tool]:
        return list_tool_metadata()

    @server.call_tool(validate_input=False)
    async def handle_call_tool(name: str, arguments: dict[str, Any] | None) -> types.CallToolResult:
        spec = _TOOL_SPEC_BY_NAME.get(name)
        if spec is None:
            logger.warning("Unknown MCP tool requested: %s", name)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Unknown tool: {name}")],
                isError=True,
            )

        try:
            input_data = spec.input_model.model_validate(arguments or {})
        except ValidationError as exc:
            redacted = redact_validation_error(exc)
            logger.warning("Input validation failed for tool %s: %s", name, redacted)
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text=f"Input validation error: {redacted}")
                ],
                isError=True,
            )

        sem = semaphores.get(name)
        try:
            async with sem if sem is not None else nullcontext():
                if spec.uses_runtime:
                    registry = await get_registry(
                        ctx.config_file,
                        on_authorize_output=ctx.on_authorize_output,
                    )
                    async with registry.request_scope():
                        output_json = await spec.handler(ctx, input_data, spec, registry)
                else:
                    output_json = await spec.handler(ctx, input_data, spec, None)
        except Exception as exc:
            redacted_exc = redact_validation_error(exc)
            logger.error("Error executing tool %s: %s", name, redacted_exc)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=redacted_exc)],
                isError=True,
            )

        return types.CallToolResult(
            content=[types.TextContent(type="text", text=output_json)],
            structuredContent={"result": output_json},
            isError=False,
        )
