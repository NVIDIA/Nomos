# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read-only health and tool-discovery compatibility endpoints."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse

from nomos.mcp_server.tools import TOOL_SPECS, list_tool_metadata


async def healthz_endpoint(request: Request) -> JSONResponse:
    """Return service liveness status."""
    return JSONResponse({"status": "ok"})


async def debug_tools_list_endpoint(request: Request, *, server_name: str) -> JSONResponse:
    """Return tool metadata compatible with NAT's GET /debug/tools/list."""
    metadata = list_tool_metadata()
    workflow_by_name = {spec.name: spec.is_workflow for spec in TOOL_SPECS}
    requested_name = request.query_params.get("name")

    if requested_name is not None:
        matched = next((tool for tool in metadata if tool.name == requested_name), None)
        if matched is None:
            return JSONResponse({"detail": f"Tool {requested_name!r} not found"}, status_code=404)
        tools_payload = [
            {
                "name": matched.name,
                "description": matched.description or "",
                "is_workflow": workflow_by_name.get(matched.name, False),
                "schema": matched.inputSchema,
            }
        ]
    else:
        tools_payload = [
            {
                "name": tool.name,
                "description": tool.description or "",
                "is_workflow": workflow_by_name.get(tool.name, False),
            }
            for tool in metadata
        ]

    return JSONResponse(
        {
            "count": len(tools_payload),
            "server_name": server_name,
            "tools": tools_payload,
        }
    )
