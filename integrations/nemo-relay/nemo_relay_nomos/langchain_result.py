# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Worker-side JSON projections for the Relay 0.11.2 LangChain host codec."""

from typing import Any

from .wire import canonical

SCHEMA = "nemo.relay.tool_result@1"


def valid_continuation(value: Any, call_id: str) -> bool:
    """Check the projections supplied by the host. It owns the opaque encoded result."""
    if (
        not isinstance(value, dict)
        or value.get("schema") != SCHEMA
        or not isinstance(value.get("result"), dict)
    ):
        return False
    cache = value.get("cache")
    content = value.get("content")
    return (
        isinstance(cache, dict)
        and cache.get("tool_call_id") == call_id
        and isinstance(cache.get("replayable"), bool)
        and isinstance(value.get("is_error"), bool)
        and "content" in value
        and (
            (content is None and not value["is_error"])
            or isinstance(content, str)
            or (isinstance(content, list) and all(isinstance(part, str | dict) for part in content))
        )
    )


def project(outcome: dict, call_id: str | None, tool_name: str, original: dict | None) -> dict:
    """Replace the matching message's content/status while preserving framework-owned state."""
    if original is not None and original["content"] is None:
        # A graph command can update state without carrying a ToolMessage to project onto.
        return original
    content = canonical(outcome).decode()
    is_error = outcome["execution_status"] != "executed"
    if original is not None:
        if outcome.get("status") == "continuation_returned":
            # The worker does not know whether execution ran, but can preserve the host message status.
            is_error = original["is_error"]
        return {**original, "content": content, "is_error": is_error}

    # No continuation (e.g. a refusal or remote executor). The host codec can rebuild
    # this portable Pydantic model without either framework installed in the worker.
    fields = {"tool_call_id": call_id or "", "name": tool_name, "content": ""}
    return {
        "schema": SCHEMA,
        "content": content,
        "is_error": is_error,
        "result": {
            "kind": "model",
            "type": "langchain_core.messages.tool.ToolMessage",
            "value": {key: {"kind": "json", "value": value} for key, value in fields.items()},
            "fields_set": sorted(fields),
        },
        "cache": {"replayable": False, "tool_call_id": call_id},
    }
