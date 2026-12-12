# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Council-API ledger source for the monitor.

In PVC-free deployments the monitor holds no database credentials and mounts
no ledger volume: it reads ledger entries through the council's
`council_ledger_page` / `council_ledger_get` tools and
renders them through the same view/verification layer as file mode
(hash re-verification, link checks, redaction).
"""

from __future__ import annotations

import json
import logging
import os
import weakref
from typing import Any

import httpx

from monitor.server.ledger import (
    DEFAULT_PAGE_LIMIT,
    FILTER_SCAN_LIMIT,
    MAX_PAGE_LIMIT,
    LedgerChainView,
    LedgerEntryView,
    _decode_cursor,
    _encode_cursor,
    _entry_from_raw,
    _entry_matches,
)
from nomos_runtime.mcp_http import call_mcp_tool_http, extract_mcp_result_payload
from nomos_runtime.mcp_ledger import ledger_mcp_endpoint, read_ledger_tool

logger = logging.getLogger(__name__)

_MCP_REQUEST_TIMEOUT = 10.0
_MCP_FALLBACK_URLS: weakref.WeakKeyDictionary[Any, set[str]] = weakref.WeakKeyDictionary()


def _is_mcp_fallback(client: Any, base_url: str) -> bool:
    try:
        urls = _MCP_FALLBACK_URLS.get(client)
    except TypeError:
        return False
    return bool(urls and base_url in urls)


def _remember_mcp_fallback(client: Any, base_url: str) -> None:
    try:
        urls = _MCP_FALLBACK_URLS.get(client)
        if urls is None:
            urls = set()
            _MCP_FALLBACK_URLS[client] = urls
        urls.add(base_url)
    except TypeError:
        return


def _decode_debug_tool_response(tool: str, response: httpx.Response) -> dict[str, Any]:
    body = response.json()
    if isinstance(body, str):
        body = json.loads(body)
    if not isinstance(body, dict):
        raise ValueError(f"unexpected {tool} response shape")
    result = body.get("result", body)
    if isinstance(result, str):
        result = json.loads(result)
    if not isinstance(result, dict):
        raise ValueError(f"unexpected {tool} response shape")
    return result


async def _call_mcp_tool(
    client: httpx.AsyncClient,
    mcp_url: str,
    tool: str,
    payload: dict[str, Any],
    auth_headers: dict[str, str],
) -> dict[str, Any]:
    """Invoke a council tool over Streamable HTTP MCP JSON-RPC."""
    rpc_result = await call_mcp_tool_http(
        client,
        mcp_url,
        tool,
        payload,
        headers=auth_headers,
        client_name="nomos-monitor-ledger",
        client_version="1",
        timeout=_MCP_REQUEST_TIMEOUT,
    )
    if rpc_result.get("isError"):
        raise ValueError(f"{tool} returned MCP error")
    decoded = extract_mcp_result_payload(rpc_result)
    if decoded is None:
        raise ValueError(f"unexpected {tool} response shape")
    return decoded


async def _call_tool(
    client: httpx.AsyncClient,
    api_url: str,
    tool: str,
    payload: dict[str, Any],
    *,
    council_token: str = "",
    bridge_token: str | None = None,
) -> dict[str, Any]:
    """Read via private Council MCP or the configured bridge transport."""
    if council_token:
        return await read_ledger_tool(
            client,
            ledger_mcp_endpoint(api_url),
            tool,
            payload,
            ledger_read_token=council_token,
            client_name="nomos-monitor",
        )
    base_url = api_url.rstrip("/")
    # A read-only MCP bridge can provide the /debug HTTP contract while
    # service-mode councils expose /mcp directly. Never reuse management credentials.
    token = os.environ.get("MONITOR_LEDGER_API_TOKEN", "") if bridge_token is None else bridge_token
    auth_headers = {"Authorization": f"Bearer {token}"} if token else {}
    protocol = os.environ.get("MONITOR_LEDGER_API_PROTOCOL", "").strip().lower()

    if base_url.endswith("/mcp"):
        return await _call_mcp_tool(client, base_url, tool, payload, auth_headers)
    if protocol == "mcp" or _is_mcp_fallback(client, base_url):
        return await _call_mcp_tool(client, f"{base_url}/mcp", tool, payload, auth_headers)

    url = f"{base_url}/debug/tools/call/{tool}"
    response = await client.post(
        url, json=payload, headers=auth_headers, timeout=10.0, follow_redirects=False
    )
    if response.status_code == 404:
        _remember_mcp_fallback(client, base_url)
        return await _call_mcp_tool(client, f"{base_url}/mcp", tool, payload, auth_headers)
    response.raise_for_status()
    return _decode_debug_tool_response(tool, response)


def _views_from_page(raw_entries: list[dict[str, Any]], chain_id: str) -> list[LedgerEntryView]:
    """Build entry views from a newest-first page, chaining link expectations.

    Entry N's content hash must equal entry N+1's previous_hash; within one
    contiguous newest-first page the successor of entry i is element i-1.
    """
    views: list[LedgerEntryView] = []
    for index, parsed in enumerate(raw_entries):
        expected_previous: str | None = None
        if index > 0:
            newer = raw_entries[index - 1]
            if newer.get("sequence") == (parsed.get("sequence") or 0) + 1:
                expected_previous = str(newer.get("previous_hash") or "")
        views.append(
            _entry_from_raw(parsed, chain_id=chain_id, expected_previous=expected_previous)
        )
    return views


def _chain_view(
    chain_id: str, head_sequence: int, head_view: LedgerEntryView | None
) -> LedgerChainView:
    entry_count = max(0, head_sequence + 1)
    signed_count = entry_count if head_view and head_view.signature_count else 0
    summary_entries: tuple[LedgerEntryView, ...] = ()
    if head_view is not None:
        summary_entries = (
            LedgerEntryView(
                **{
                    **head_view.__dict__,
                    "source": "council-api",
                    "sequence": entry_count - 1,
                    "entry_type": "__summary__",
                    "payload": {"entry_count": entry_count},
                    "metadata": {"signed_count": signed_count},
                }
            ),
        )
    return LedgerChainView(
        chain_id=chain_id,
        source="council-api",
        entries=summary_entries,
        is_valid=head_view.hash_valid if head_view else True,
        head_hash=head_view.content_hash if head_view else "",
        head_sequence=head_sequence,
        broken_at=None if (head_view is None or head_view.hash_valid) else head_sequence,
    )


async def load_ledger_page_from_api(
    client: httpx.AsyncClient,
    api_url: str,
    *,
    limit: int = DEFAULT_PAGE_LIMIT,
    cursor: str = "",
    chain_id: str = "",
    entry_type: str = "",
    query: str = "",
    integrity: str = "",
    validate: bool = False,
    council_token: str = "",
    bridge_token: str | None = None,
) -> dict[str, Any]:
    """Load one ledger page through the council API (same shape as file mode)."""
    limit = max(1, min(limit, MAX_PAGE_LIMIT))
    fetch_limit = FILTER_SCAN_LIMIT if any((entry_type, query, integrity)) else limit
    fetch_limit = min(fetch_limit, 200)  # council-side page cap

    try:
        before = _decode_cursor(cursor)
        # Resolve the chain head first so cursors stay consistent.
        head_page = await _call_tool(
            client,
            api_url,
            "council_ledger_page",
            {"cursor": None, "limit": 1},
            council_token=council_token,
            bridge_token=bridge_token,
        )
        if head_page.get("error"):
            raise ValueError(str(head_page["error"]))
        council_chain_id = str(head_page.get("chain_id") or "")
        head_sequence = int(head_page.get("head_sequence", -1))
        head_raw = (head_page.get("entries") or [None])[0]

        if chain_id and council_chain_id != chain_id:
            return _empty_page(limit, validate, error="")

        head_view = (
            _entry_from_raw(head_raw, chain_id=council_chain_id, expected_previous=None)
            if head_raw
            else None
        )
        chain = _chain_view(council_chain_id, head_sequence, head_view)

        before_seq = before.get(council_chain_id, head_sequence + 1)
        page_views: list[LedgerEntryView] = []
        next_cursor_seq: int | None = None
        if head_sequence >= 0 and before_seq > 0:
            page = await _call_tool(
                client,
                api_url,
                "council_ledger_page",
                {"cursor": before_seq - 1, "limit": fetch_limit},
                council_token=council_token,
                bridge_token=bridge_token,
            )
            if page.get("error"):
                raise ValueError(str(page["error"]))
            raw_entries = list(page.get("entries") or [])
            views = _views_from_page(raw_entries, council_chain_id)
            for view in views:
                if _entry_matches(view, entry_type=entry_type, query=query, integrity=integrity):
                    page_views.append(view)
                    if len(page_views) >= limit:
                        break
            raw_next = page.get("next_cursor")
            if page_views:
                next_cursor_seq = page_views[-1].sequence
            elif raw_next is not None:
                next_cursor_seq = int(raw_next) + 1

        has_more = bool(page_views) and (next_cursor_seq or 0) > 0
        next_before = dict(before)
        if next_cursor_seq is not None:
            next_before[council_chain_id] = next_cursor_seq

        entry_count = max(0, head_sequence + 1)
        signed = chain.summary().get("signed_count", 0)
        return {
            "chains": [chain.summary()],
            "entries": [view.summary() for view in page_views],
            "next_cursor": _encode_cursor(next_before) if has_more else "",
            "has_more": has_more,
            "page_limit": limit,
            "validation_mode": "full" if validate else "fast",
            "summary": {
                "chain_count": 1,
                "entry_count": entry_count,
                "valid_chain_count": 1 if chain.is_valid else 0,
                "invalid_chain_count": 0 if chain.is_valid else 1,
                "signed_entry_count": signed,
                "unsigned_entry_count": max(0, entry_count - signed),
            },
        }
    except Exception as exc:
        logger.warning("council ledger API unavailable: %s", type(exc).__name__)
        return _empty_page(limit, validate, error="council ledger API unavailable")


class LedgerAPIUnavailableError(Exception):
    """The Council failed to return a usable ledger page."""


async def get_ledger_entry_from_api(
    client: httpx.AsyncClient,
    api_url: str,
    *,
    chain_id: str,
    sequence: int,
    council_token: str = "",
    bridge_token: str | None = None,
) -> dict[str, Any] | None:
    """Fetch one entry (with its successor for link verification) via the API."""
    try:
        page = await _call_tool(
            client,
            api_url,
            "council_ledger_page",
            {"cursor": sequence + 1, "limit": 2},
            council_token=council_token,
            bridge_token=bridge_token,
        )
        council_chain_id = page.get("chain_id")
        raw_entries = page.get("entries")
        if (
            page.get("error")
            or not isinstance(council_chain_id, str)
            or not council_chain_id
            or not isinstance(raw_entries, list)
        ):
            raise ValueError("invalid Council ledger page")
        if chain_id and council_chain_id != chain_id:
            return None
        views = _views_from_page(raw_entries, council_chain_id)
        for view in views:
            if view.sequence == sequence:
                return view.detail()
        return None
    except Exception as exc:
        logger.warning("council ledger API unavailable: %s", type(exc).__name__)
        raise LedgerAPIUnavailableError from exc


def _empty_page(limit: int, validate: bool, *, error: str) -> dict[str, Any]:
    page: dict[str, Any] = {
        "chains": [],
        "entries": [],
        "next_cursor": "",
        "has_more": False,
        "page_limit": limit,
        "validation_mode": "full" if validate else "fast",
        "summary": {
            "chain_count": 0,
            "entry_count": 0,
            "valid_chain_count": 0,
            "invalid_chain_count": 0,
            "signed_entry_count": 0,
            "unsigned_entry_count": 0,
        },
    }
    if error:
        page["error"] = error
    return page
