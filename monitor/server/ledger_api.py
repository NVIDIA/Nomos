# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Council-API ledger source for the monitor.

In PVC-free deployments the monitor holds no database credentials and mounts
no ledger volume. It reads through the Council Service's MCP ledger tools or
the optional Assurance reader bridge and uses the file-mode verification layer
(hash re-verification, link checks, redaction).
"""

from __future__ import annotations

import asyncio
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
    empty_ledger_page,
    ledger_validation,
)
from nomos_runtime.mcp_http import call_mcp_tool_http, extract_mcp_result_payload

logger = logging.getLogger(__name__)

COUNCIL_PAGE_LIMIT = 200  # council_ledger_page's own cap
# A full check walks the chain one council page at a time. Past this many
# entries it stops and reports how far it got instead of holding the request.
MAX_VALIDATED_ENTRIES = 20_000
MAX_VALIDATION_SECONDS = 15.0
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


class LedgerUnavailableError(RuntimeError):
    """The Council Service or Assurance bridge could not serve the ledger."""


async def _call_tool(
    client: httpx.AsyncClient,
    api_url: str,
    tool: str,
    payload: dict[str, Any],
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Invoke a council tool via debug HTTP or Streamable HTTP `/mcp`."""
    base_url = api_url.rstrip("/")
    agent_token = os.environ.get("MONITOR_LEDGER_AGENT_TOKEN", "")
    if agent_token:
        mcp_url = base_url if base_url.endswith("/mcp") else f"{base_url}/mcp"
        async with asyncio.timeout_at(deadline), asyncio.timeout(_MCP_REQUEST_TIMEOUT):
            return await _call_mcp_tool(
                client, mcp_url, tool, payload, {"Authorization": f"Bearer {agent_token}"}
            )

    # A read-only MCP bridge can provide the /debug HTTP contract while
    # service-mode councils expose /mcp directly. Never reuse management credentials.
    token = os.environ.get("MONITOR_LEDGER_API_TOKEN", "")
    auth_headers = {"Authorization": f"Bearer {token}"} if token else {}
    protocol = os.environ.get("MONITOR_LEDGER_API_PROTOCOL", "").strip().lower()

    async with asyncio.timeout_at(deadline):
        if base_url.endswith("/mcp"):
            return await _call_mcp_tool(client, base_url, tool, payload, auth_headers)
        if protocol == "mcp" or _is_mcp_fallback(client, base_url):
            return await _call_mcp_tool(client, f"{base_url}/mcp", tool, payload, auth_headers)

        url = f"{base_url}/debug/tools/call/{tool}"
        response = await client.post(url, json=payload, headers=auth_headers, timeout=10.0)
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
                    "metadata": {},
                }
            ),
        )
    head_valid = head_view is None or (head_view.hash_valid and head_view.link_valid)
    return LedgerChainView(
        chain_id=chain_id,
        source="council-api",
        entries=summary_entries,
        is_valid=head_valid,
        head_hash=head_view.content_hash if head_view else "",
        head_sequence=head_sequence,
        broken_at=None if head_valid else head_sequence,
    )


def _matches_snapshot_scope(page: dict[str, Any], council_id: str, chain: LedgerChainView) -> bool:
    reported_head = page.get("head_sequence")
    return (
        page.get("council_id", "") == council_id
        and page.get("chain_id") == chain.chain_id
        and type(reported_head) is int
        and reported_head >= chain.head_sequence
    )


def _starts_at_snapshot_head(entries: list, chain: LedgerChainView) -> bool:
    return bool(
        entries
        and isinstance(entries[0], dict)
        and entries[0].get("sequence") == chain.head_sequence
        and entries[0].get("content_hash") == chain.head_hash
    )


async def _validate_chain(
    client: httpx.AsyncClient,
    api_url: str,
    *,
    council_id: str,
    chain: LedgerChainView,
    deadline: float,
) -> dict[str, Any]:
    """Walk the chain from its head towards genesis, checking every entry.

    Each entry's hash is recomputed, and it must be the hash its successor
    names as `previous_hash`. A sequence the council does not return is a break.
    """
    expected_sequence = chain.head_sequence
    successor_previous: str | None = None
    validated = 0
    signed = 0
    broken_at = chain.broken_at
    type_counts: dict[str, int] = {}
    loop = asyncio.get_running_loop()
    while 0 <= expected_sequence and validated < MAX_VALIDATED_ENTRIES:
        if loop.time() >= deadline:
            break
        page_limit = min(COUNCIL_PAGE_LIMIT, MAX_VALIDATED_ENTRIES - validated)
        try:
            page = await _call_tool(
                client,
                api_url,
                "council_ledger_page",
                _tool_args(council_id, cursor=expected_sequence, limit=page_limit),
                deadline=deadline,
            )
        except (TimeoutError, httpx.TimeoutException):
            break
        if page.get("error"):
            raise ValueError(str(page["error"]))
        if not _matches_snapshot_scope(page, council_id, chain):
            break
        raw_entries = list(page.get("entries") or [])
        if not validated and not _starts_at_snapshot_head(raw_entries, chain):
            break
        if not raw_entries:
            broken_at = expected_sequence
            break
        if len(raw_entries) > page_limit:
            raise ValueError("ledger validation page exceeds the requested limit")
        for raw in raw_entries:
            if loop.time() >= deadline:
                break
            view = _entry_from_raw(
                raw, chain_id=chain.chain_id, expected_previous=successor_previous
            )
            if view.sequence != expected_sequence:
                # Entries between the two are missing.
                broken_at = expected_sequence
                expected_sequence = -1
                break
            # Genesis is exempt from the link check in the shared view; it must
            # still be the entry its successor points back to.
            linked = successor_previous is None or view.content_hash == successor_previous
            if not (view.hash_valid and view.link_valid and linked):
                broken_at = view.sequence
            validated += 1
            signed += 1 if view.signature_count else 0
            type_counts[view.entry_type] = type_counts.get(view.entry_type, 0) + 1
            successor_previous = view.previous_hash
            expected_sequence -= 1
    entry_count = chain.head_sequence + 1
    complete = validated == entry_count
    return {
        "is_valid": broken_at is None,
        "broken_at": broken_at,
        "signed_count": signed if complete else None,
        "type_counts": type_counts,
        "fully_validated": complete,
        "validated_entries": max(1, validated),
    }


def _tool_args(council_id: str, **args: Any) -> dict[str, Any]:
    """Tool arguments, naming the council only when one was selected."""
    return {**args, "council_id": council_id} if council_id else args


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
    council_id: str = "",
    allowed_councils: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Load one ledger page through the council API (same shape as file mode).

    Named selections filter the upstream default unless the operator explicitly allows retargeting.
    """
    limit = max(1, min(limit, MAX_PAGE_LIMIT))
    fetch_limit = FILTER_SCAN_LIMIT if any((entry_type, query, integrity)) else limit
    fetch_limit = min(fetch_limit, COUNCIL_PAGE_LIMIT)
    deadline = asyncio.get_running_loop().time() + MAX_VALIDATION_SECONDS if validate else None

    try:
        before = _decode_cursor(cursor)
        # Resolve the chain head first so cursors stay consistent.
        head_page = await _call_tool(
            client,
            api_url,
            "council_ledger_page",
            _tool_args(council_id if council_id in allowed_councils else "", cursor=None, limit=1),
            deadline=deadline,
        )
        if head_page.get("error"):
            raise ValueError(str(head_page["error"]))
        if council_id and head_page.get("council_id") != council_id:
            return empty_ledger_page(limit, validate, error="selected Council is unavailable")
        council_chain_id = str(head_page.get("chain_id") or "")
        reported_head_sequence = head_page.get("head_sequence", -1)
        if validate and (type(reported_head_sequence) is not int or reported_head_sequence < -1):
            return empty_ledger_page(
                limit, validate, error="ledger snapshot could not be established"
            )
        head_sequence = int(reported_head_sequence)
        head_raw = (head_page.get("entries") or [None])[0]

        if chain_id and council_chain_id != chain_id:
            return empty_ledger_page(limit, validate, error="")

        head_view = (
            _entry_from_raw(head_raw, chain_id=council_chain_id, expected_previous=None)
            if head_raw
            else None
        )
        chain = _chain_view(council_chain_id, head_sequence, head_view)
        snapshot_council_id = council_id
        can_scan = validate
        if validate:
            reported_council_id = head_page.get("council_id", "")
            # A legacy single-scope endpoint may omit the Council ID. A named
            # selection requires the upstream to confirm that identity.
            if (
                not isinstance(reported_council_id, str)
                or (council_id and reported_council_id != council_id)
                or not council_chain_id
                or (head_sequence == -1 and head_view is not None)
                or (
                    head_sequence >= 0
                    and (head_view is None or head_view.sequence != head_sequence)
                )
            ):
                return empty_ledger_page(
                    limit, validate, error="ledger snapshot could not be established"
                )
            snapshot_council_id = reported_council_id

        before_seq = before.get(council_chain_id, head_sequence + 1)
        page_views: list[LedgerEntryView] = []
        next_cursor_seq: int | None = None
        if head_sequence >= 0 and before_seq > 0:
            try:
                page = await _call_tool(
                    client,
                    api_url,
                    "council_ledger_page",
                    _tool_args(snapshot_council_id, cursor=before_seq - 1, limit=fetch_limit),
                    deadline=deadline,
                )
            except (TimeoutError, httpx.TimeoutException):
                if not validate:
                    raise
                page = None
            if page is not None and page.get("error"):
                raise ValueError(str(page["error"]))
            if (
                page is not None
                and validate
                and not _matches_snapshot_scope(page, snapshot_council_id, chain)
            ):
                page = None
            raw_entries = list(page.get("entries") or []) if page is not None else []
            if (
                page is not None
                and validate
                and before_seq == head_sequence + 1
                and not _starts_at_snapshot_head(raw_entries, chain)
            ):
                page = None
            if page is not None and council_id and page.get("council_id") != council_id:
                return empty_ledger_page(limit, validate, error="selected Council is unavailable")
            if page is None:
                can_scan = False
            else:
                views = _views_from_page(raw_entries, council_chain_id)
                for view in views:
                    if _entry_matches(
                        view, entry_type=entry_type, query=query, integrity=integrity
                    ):
                        page_views.append(view)
                        if len(page_views) >= limit:
                            break
                raw_next = page.get("next_cursor")
                if page_views:
                    next_cursor_seq = page_views[-1].sequence
                elif raw_next is not None:
                    next_cursor_seq = int(raw_next) + 1

        has_more = next_cursor_seq is not None and 0 < next_cursor_seq < before_seq
        next_before = dict(before)
        if next_cursor_seq is not None:
            next_before[council_chain_id] = next_cursor_seq

        entry_count = max(0, head_sequence + 1)
        chain_summary = chain.summary()
        if can_scan and deadline is not None and head_view is not None:
            chain_summary.update(
                await _validate_chain(
                    client,
                    api_url,
                    council_id=snapshot_council_id,
                    chain=chain,
                    deadline=deadline,
                )
            )
        chains = [chain_summary]
        return {
            "chains": chains,
            "entries": [view.summary() for view in page_views],
            "next_cursor": _encode_cursor(next_before) if has_more else "",
            "has_more": has_more,
            "page_limit": limit,
            **ledger_validation(chains, entry_count, requested=validate),
        }
    except Exception as exc:
        logger.warning("council ledger API unavailable (%s)", type(exc).__name__)
        raise LedgerUnavailableError("council ledger API unavailable") from None


async def get_ledger_entry_from_api(
    client: httpx.AsyncClient,
    api_url: str,
    *,
    chain_id: str,
    sequence: int,
    council_id: str = "",
    allowed_councils: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """Fetch one entry (with its successor for link verification) via the API."""
    try:
        page = await _call_tool(
            client,
            api_url,
            "council_ledger_page",
            _tool_args(
                council_id if council_id in allowed_councils else "", cursor=sequence + 1, limit=2
            ),
        )
        if page.get("error"):
            raise ValueError(str(page["error"]))
        if council_id and page.get("council_id") != council_id:
            return None
        council_chain_id = str(page.get("chain_id") or "")
        if chain_id and council_chain_id != chain_id:
            return None
        raw_entries = list(page.get("entries") or [])
        views = _views_from_page(raw_entries, council_chain_id)
        for view in views:
            if view.sequence == sequence:
                return view.detail()
        return None
    except Exception as exc:
        logger.warning("council ledger API unavailable (%s)", type(exc).__name__)
        raise LedgerUnavailableError("council ledger API unavailable") from None
