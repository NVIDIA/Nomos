# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Authenticated, read-only bridge to Nomos's internal stateless MCP council.

NAT exposes tool discovery under /debug, but tool calls use /mcp. The bridge
terminates its own reader credential and uses a dedicated Council ledger
read credential upstream. It needs neither an agent token nor
database access. Ledger signature and chain verification remain in the observer.
"""

from __future__ import annotations

import asyncio
import hmac
import os
import ssl
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nomos_runtime import ClientTLSConfig, require_secure_url, strict_transport_profile
from nomos_runtime.mcp_ledger import (
    READ_TIMEOUT_SECONDS,
    ledger_mcp_endpoint,
    read_ledger_tool,
)

MAX_REQUEST_BYTES = 4096


class PageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    council_id: str = Field(default="", max_length=200)
    cursor: int | None = Field(default=None, ge=0)
    limit: int = Field(default=100, ge=1, le=200)


class EntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    council_id: str = Field(default="", max_length=200)
    sequence: int = Field(ge=0)


def create_app(
    *,
    upstream_url: str | None = None,
    council_id: str | None = None,
    token: str | None = None,
    ledger_read_token: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> FastAPI:
    upstream_url = os.environ["COUNCIL_SOURCE_URL"] if upstream_url is None else upstream_url
    council_id = os.environ["COUNCIL_ID"] if council_id is None else council_id
    token = os.environ["SOURCE_TOKEN"] if token is None else token
    endpoint = ledger_mcp_endpoint(upstream_url)
    if not token or not council_id or len(council_id) > 200:
        raise ValueError("SOURCE_TOKEN and COUNCIL_ID are required")
    if ledger_read_token is None:
        ledger_read_token = os.environ.get("COUNCIL_LEDGER_READ_TOKEN", "")
    if not ledger_read_token or ledger_read_token == token:
        raise ValueError("A separate COUNCIL_LEDGER_READ_TOKEN is required")
    tls = ClientTLSConfig.from_env("COUNCIL_SOURCE")
    require_secure_url(
        upstream_url,
        tls=tls,
        label="COUNCIL_SOURCE_URL",
        strict=strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE")),
    )
    tls_kwargs = tls.httpx_kwargs()

    @asynccontextmanager
    async def lifespan(app):
        if client is not None:
            yield
        else:
            async with httpx.AsyncClient(trust_env=False, **tls_kwargs) as owned_client:
                app.state.client = owned_client
                yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.client = client
    auth = HTTPBearer(auto_error=False)

    def authenticate(credentials: HTTPAuthorizationCredentials | None = Depends(auth)):
        if credentials is None or not hmac.compare_digest(
            credentials.credentials.encode(), token.encode()
        ):
            raise HTTPException(
                401, "Authentication required", headers={"WWW-Authenticate": "Bearer"}
            )

    @app.middleware("http")
    async def prevent_caching(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def arguments(request: Request, model: type[PageRequest] | type[EntryRequest]) -> dict:
        data = bytearray()
        try:
            async with asyncio.timeout(READ_TIMEOUT_SECONDS):
                async for chunk in request.stream():
                    data.extend(chunk)
                    if len(data) > MAX_REQUEST_BYTES:
                        raise HTTPException(413, "Ledger request exceeds 4 KiB limit")
            value = model.model_validate_json(data)
        except TimeoutError as exc:
            raise HTTPException(408, "Ledger request timed out") from exc
        except ValidationError as exc:
            raise HTTPException(422, "Invalid ledger request") from exc
        if "council_id" in value.model_fields_set and value.council_id != council_id:
            raise HTTPException(404, "Unknown council")
        return {**value.model_dump(), "council_id": council_id}

    async def read(tool: str, fields: dict) -> dict:
        try:
            payload = await read_ledger_tool(
                app.state.client,
                endpoint,
                tool,
                fields,
                ledger_read_token=ledger_read_token,
                client_name="nomos-assurance-reader",
                timeout_seconds=READ_TIMEOUT_SECONDS,
            )
            if payload.get("council_id") != council_id:
                raise ValueError("invalid ledger tool result")
            return payload
        except (
            httpx.HTTPError,
            ssl.SSLError,
            TimeoutError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            # Errors may contain private upstream payloads, URLs, or credentials.
            raise HTTPException(502, "Council ledger read failed") from exc

    @app.get("/healthz")
    def health():
        return {"status": "up", "synthetic": False}

    @app.post("/debug/tools/call/council_ledger_page", dependencies=[Depends(authenticate)])
    async def page(request: Request):
        return await read("council_ledger_page", await arguments(request, PageRequest))

    @app.post("/debug/tools/call/council_ledger_get", dependencies=[Depends(authenticate)])
    async def get(request: Request):
        return await read("council_ledger_get", await arguments(request, EntryRequest))

    return app
