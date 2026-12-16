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
from dataclasses import replace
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

logger = logging.getLogger(__name__)

# The council serves at most this many entries per page.
COUNCIL_PAGE_CAP = 200
# Bound the work of an optional full history check independently of request timeouts.
VALIDATION_TIMEOUT_SECONDS = 15.0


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
) -> dict[str, Any]:
    """Invoke a council tool via debug HTTP or Streamable HTTP `/mcp`."""
    base_url = api_url.rstrip("/")
    agent_token = os.environ.get("MONITOR_LEDGER_AGENT_TOKEN", "")
    if agent_token:
        mcp_url = base_url if base_url.endswith("/mcp") else f"{base_url}/mcp"
        async with asyncio.timeout(_MCP_REQUEST_TIMEOUT):
            return await _call_mcp_tool(
                client, mcp_url, tool, payload, {"Authorization": f"Bearer {agent_token}"}
            )

    # A read-only MCP bridge can provide the /debug HTTP contract while
    # service-mode councils expose /mcp directly. Never reuse management credentials.
    token = os.environ.get("MONITOR_LEDGER_API_TOKEN", "")
    auth_headers = {"Authorization": f"Bearer {token}"} if token else {}
    protocol = os.environ.get("MONITOR_LEDGER_API_PROTOCOL", "").strip().lower()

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


def _views_from_page(
    raw_entries: list[dict[str, Any]],
    chain_id: str,
    public_keys: list[bytes] | None = None,
    *,
    newer_than_first: dict[str, Any] | None = None,
) -> list[LedgerEntryView]:
    """Build entry views from a newest-first page, chaining link expectations.

    Entry N's content hash must equal entry N+1's previous_hash; within one
    contiguous newest-first page the successor of entry i is element i-1.
    ``newer_than_first`` is the raw entry that precedes this page (the last
    entry of the newer page), so a link that straddles a page boundary is
    checked too.
    """
    views: list[LedgerEntryView] = []
    for index, parsed in enumerate(raw_entries):
        expected_previous: str | None = None
        newer = raw_entries[index - 1] if index > 0 else newer_than_first
        if newer is not None and newer.get("sequence") == (parsed.get("sequence") or 0) + 1:
            expected_previous = str(newer.get("previous_hash") or "")
        views.append(
            _entry_from_raw(
                parsed,
                chain_id=chain_id,
                expected_previous=expected_previous,
                public_keys=public_keys,
            )
        )
    return views


def _chain_view(
    chain_id: str, head_sequence: int, head_view: LedgerEntryView | None
) -> LedgerChainView:
    entry_count = max(0, head_sequence + 1)
    signed_count = entry_count if head_view and head_view.signature_count else 0
    # Fast mode only inspects the head; a head whose signature fails against
    # the trusted keys is as broken as a head whose hash does not match.
    head_ok = head_view is None or (head_view.hash_valid and head_view.signature_valid is not False)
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
        is_valid=head_ok,
        head_hash=head_view.content_hash if head_view else "",
        head_sequence=head_sequence,
        broken_at=None if head_ok else head_sequence,
    )


def _fold_page_failures(chain: LedgerChainView, views: list[LedgerEntryView]) -> LedgerChainView:
    """Carry a failure observed anywhere in the fetched page into the chain summary.

    The summary is built from the head alone, but the page below it has already
    been verified; an older entry whose hash, link or signature fails must not
    sit under a chain still reported as valid.
    """
    failed = [
        view.sequence
        for view in views
        if not view.hash_valid or not view.link_valid or view.signature_valid is False
    ]
    if not failed:
        return chain
    broken_at = min(failed)
    if chain.broken_at is not None:
        broken_at = min(broken_at, chain.broken_at)
    return replace(chain, is_valid=False, broken_at=broken_at)


class _LedgerValidationError(ValueError):
    """The Council replied, but its pages cannot establish a consistent ledger."""


async def _validate_whole_chain(
    client: httpx.AsyncClient,
    api_url: str,
    chain: LedgerChainView,
    head_sequence: int,
    *,
    public_keys: list[bytes] | None,
    display_views: list[LedgerEntryView],
) -> tuple[LedgerChainView, list[LedgerEntryView]]:
    """Validate history and return the display rows from that same walk.

    The display page is capped, so ``validate=True`` must not stop there: an
    older forged or unsigned entry has to reach the chain summary even when it
    sits beyond the first page. Display pagination is left untouched.
    """
    displayed_hashes = {view.sequence: view.content_hash for view in display_views}
    validated_display: dict[int, LedgerEntryView] = {}
    signatures_verified = bool(public_keys)
    expected = head_sequence
    newer: dict[str, Any] | None = None  # last entry of the previous (newer) page
    while expected >= 0:
        # Every successful request consumes at least one expected sequence, so
        # the entire walk is bounded by head_sequence + 1 requests.
        cursor = expected
        requested_limit = min(COUNCIL_PAGE_CAP, expected + 1)
        page = await _call_tool(
            client, api_url, "council_ledger_page", {"cursor": cursor, "limit": requested_limit}
        )
        if page.get("error"):
            raise ValueError(str(page["error"]))
        if page.get("chain_id") != chain.chain_id:
            raise _LedgerValidationError("ledger chain changed during validation")
        raw_entries = page.get("entries")
        if not isinstance(raw_entries, list) or not 1 <= len(raw_entries) <= requested_limit:
            raise _LedgerValidationError("invalid ledger validation page size")
        for raw in raw_entries:
            if not isinstance(raw, dict):
                raise _LedgerValidationError("invalid ledger entry")
            sequence = raw.get("sequence")
            if type(sequence) is not int or sequence != expected or expected < 0:
                raise _LedgerValidationError(
                    "ledger validation requires contiguous descending sequences"
                )
            expected -= 1
        if newer is None and raw_entries[0].get("content_hash") != chain.head_hash:
            raise _LedgerValidationError("ledger head changed during validation")
        views = _views_from_page(raw_entries, chain.chain_id, public_keys, newer_than_first=newer)
        if newer is None:
            chain = _chain_view(chain.chain_id, head_sequence, views[0])
        chain = _fold_page_failures(chain, views)
        for view in views:
            displayed_hash = displayed_hashes.get(view.sequence)
            if displayed_hash is not None:
                if view.content_hash != displayed_hash:
                    raise _LedgerValidationError("ledger display page changed during validation")
                # The earlier read selected the row. Its integrity and
                # signature metadata must come from the validated walk.
                validated_display[view.sequence] = view
        newer = raw_entries[-1]
        if any(view.signature_valid is not True for view in views):
            signatures_verified = False
        raw_next = page.get("next_cursor")
        if expected >= 0:
            if type(raw_next) is not int or raw_next != expected or raw_next >= cursor:
                raise _LedgerValidationError(
                    "ledger cursor does not match the next expected sequence"
                )
        else:
            if raw_next is not None:
                raise _LedgerValidationError("ledger cursor continues past genesis")
            # The API's outer chain ID is asserted. The genesis payload is
            # covered by the entry hash and by its signature when keys are set.
            genesis_payload = newer.get("payload")
            if (
                not isinstance(genesis_payload, dict)
                or not chain.chain_id
                or genesis_payload.get("chain_id") != chain.chain_id
            ):
                chain = replace(chain, is_valid=False, broken_at=0)
    if len(validated_display) != len(display_views):
        raise _LedgerValidationError("ledger display page does not match validated sequences")
    return (
        replace(
            chain,
            fully_validated=True,
            signatures_verified=signatures_verified and chain.is_valid,
        ),
        [validated_display[view.sequence] for view in display_views],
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
    public_keys: list[bytes] | None = None,
    validation_lock: asyncio.Lock | None = None,
) -> dict[str, Any]:
    """Load one ledger page through the council API (same shape as file mode)."""
    limit = max(1, min(limit, MAX_PAGE_LIMIT))
    fetch_limit = FILTER_SCAN_LIMIT if any((entry_type, query, integrity)) else limit
    fetch_limit = min(fetch_limit, COUNCIL_PAGE_CAP)

    try:
        before = _decode_cursor(cursor)
        # Resolve the chain head first so cursors stay consistent.
        head_page = await _call_tool(
            client, api_url, "council_ledger_page", {"cursor": None, "limit": 1}
        )
        if head_page.get("error"):
            raise ValueError(str(head_page["error"]))
        council_chain_id = str(head_page.get("chain_id") or "")
        head_sequence = head_page.get("head_sequence")
        if type(head_sequence) is not int or head_sequence < -1:
            raise _LedgerValidationError("invalid ledger head sequence")
        head_entries = head_page.get("entries")
        if not isinstance(head_entries, list) or len(head_entries) != int(head_sequence >= 0):
            raise _LedgerValidationError("ledger head does not match its entries")
        head_raw = head_entries[0] if head_entries else None
        if head_entries and (
            not isinstance(head_raw, dict)
            or type(head_raw.get("sequence")) is not int
            or head_raw["sequence"] != head_sequence
        ):
            raise _LedgerValidationError("invalid ledger head entry")

        if chain_id and council_chain_id != chain_id:
            return _empty_page(limit, validate)

        head_view = (
            _entry_from_raw(
                head_raw,
                chain_id=council_chain_id,
                expected_previous=None,
                public_keys=public_keys,
            )
            if head_raw
            else None
        )
        chain = _chain_view(council_chain_id, head_sequence, head_view)

        before_seq = before.get(council_chain_id, head_sequence + 1)
        views: list[LedgerEntryView] = []
        raw_next = None
        if head_sequence >= 0 and before_seq > 0:
            page = await _call_tool(
                client,
                api_url,
                "council_ledger_page",
                {"cursor": before_seq - 1, "limit": fetch_limit},
            )
            if page.get("error"):
                raise ValueError(str(page["error"]))
            raw_entries = page.get("entries")
            if validate and (
                page.get("chain_id") != council_chain_id
                or not isinstance(raw_entries, list)
                or len(raw_entries) > fetch_limit
            ):
                raise _LedgerValidationError("invalid ledger display page")
            views = _views_from_page(list(raw_entries or []), council_chain_id, public_keys)
            raw_next = page.get("next_cursor")

        if validate:
            if head_sequence >= 0:
                lock = validation_lock if validation_lock is not None else asyncio.Lock()
                if lock.locked():
                    return _empty_page(
                        limit, validate, error="ledger validation already in progress"
                    )
                try:
                    async with lock, asyncio.timeout(VALIDATION_TIMEOUT_SECONDS):
                        chain, views = await _validate_whole_chain(
                            client,
                            api_url,
                            chain,
                            head_sequence,
                            public_keys=public_keys,
                            display_views=views,
                        )
                except TimeoutError:
                    return _empty_page(
                        limit, validate, error="ledger validation exceeded time budget"
                    )
            else:
                chain = replace(chain, fully_validated=True)
        else:
            chain = _fold_page_failures(chain, views)

        page_views = [
            view
            for view in views
            if _entry_matches(view, entry_type=entry_type, query=query, integrity=integrity)
        ][:limit]
        next_cursor_seq: int | None = None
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
            "chains": [{**chain.summary(), "fully_validated": chain.fully_validated}],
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
    except _LedgerValidationError:
        if validate:
            return _empty_page(limit, validate, error="ledger snapshot could not be verified")
        raise LedgerUnavailableError("council ledger API unavailable") from None
    except Exception as exc:
        logger.warning("council ledger API unavailable (%s)", type(exc).__name__)
        raise LedgerUnavailableError("council ledger API unavailable") from None


async def get_ledger_entry_from_api(
    client: httpx.AsyncClient,
    api_url: str,
    *,
    chain_id: str,
    sequence: int,
    public_keys: list[bytes] | None = None,
) -> dict[str, Any] | None:
    """Fetch one entry (with its successor for link verification) via the API."""
    try:
        page = await _call_tool(
            client,
            api_url,
            "council_ledger_page",
            {"cursor": sequence + 1, "limit": 2},
        )
        if page.get("error"):
            raise ValueError(str(page["error"]))
        council_chain_id = str(page.get("chain_id") or "")
        if chain_id and council_chain_id != chain_id:
            return None
        raw_entries = list(page.get("entries") or [])
        views = _views_from_page(raw_entries, council_chain_id, public_keys)
        for view in views:
            if view.sequence == sequence:
                return view.detail()
        return None
    except Exception as exc:
        logger.warning("council ledger API unavailable (%s)", type(exc).__name__)
        raise LedgerUnavailableError("council ledger API unavailable") from None


def _empty_page(limit: int, validate: bool, *, error: str = "") -> dict[str, Any]:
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
