# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Project provider traffic to schema and call metadata. Never record message or argument values."""

import hashlib
import json
import re

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
CORRECTION_PREFIX = "Nomos withheld the entire previous proposal before any tool ran."


MAX_ERROR_BYTES = 8192
# Only protocol vocabulary can enter diagnostics. Unknown words (including user data and tool arguments) are discarded.
_ERROR_FIELDS = {
    "messages",
    "content",
    "system",
    "tools",
    "tool_choice",
    "input_schema",
    "properties",
    "items",
    "required",
    "additionalproperties",
    "maxitems",
    "minimum",
    "maximum",
    "pattern",
    "strict",
    "defer_loading",
    "tool_reference",
    "tool_result",
    "tool_use",
    "tool_use_id",
    "cache_control",
    "thinking",
    "redacted_thinking",
    "budget_tokens",
    "max_tokens",
    "output_config",
    "type",
    "name",
    "betas",
    "anthropic-beta",
    "signature",
    "temperature",
    "effort",
    "role",
    "description",
    "nomos",
}
_ERROR_TERMS = _ERROR_FIELDS | {
    "structured outputs",
    "not supported",
    "not allowed",
    "must be",
    "invalid",
    "invalid_request_error",
    "cache breakpoint",
    "cache control",
    "tool search",
    "consecutive",
    "immediately follow",
    "too many",
    "not found",
    "missing",
    "must match",
    "parallel tool",
    "same",
    "extended thinking",
    "tool reference",
    "unknown tool",
    "all tools",
    "context",
    "schema",
    "beta",
}
_PATH = re.compile(
    r"(?<![\w-])(?:messages|tools|system|tool_choice|output_config)(?:[.\[]+[a-zA-Z0-9_-]+\]?)+", re.I
)


def error_metadata(raw):
    """Classify a bounded provider error using only fixed-vocabulary codes and numeric protocol indices."""
    if raw is None:
        return {}
    try:
        error = json.loads(raw)["error"]
        message = error.get("message", "") if isinstance(error, dict) else ""
        if not isinstance(message, str):
            return {}
        message = message.lower()
        paths = set()
        for match in _PATH.finditer(message):
            parts = re.findall(r"[a-z0-9_-]+", match.group())
            safe = []
            for part in parts[:12]:
                if part not in _ERROR_FIELDS and not (part.isdecimal() and len(part) <= 4):
                    break
                safe.append(part)
            if len(safe) > 1:
                paths.add(".".join(safe))
        return {"terms": sorted(term for term in _ERROR_TERMS if term in message), "paths": sorted(paths)[:8]}
    except (KeyError, TypeError, ValueError, RecursionError):
        return {}


def request_metadata(raw):
    try:
        body = json.loads(raw)
        if not isinstance(body, dict) or not isinstance(body.get("tools", []), list):
            raise ValueError("unrecognized provider request")
        system = body.get("system", "")
        blocks = (
            [system]
            if isinstance(system, str)
            else [block.get("text", "") for block in system if isinstance(block, dict)]
        )
        tools = []
        for tool in body.get("tools", []):
            if not isinstance(tool, dict):
                continue
            name = tool.get("name")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,256}", name):
                continue
            schema = tool.get("input_schema")
            schema = schema if isinstance(schema, dict) else {}
            tools.append(
                {
                    "name": name,
                    "input_schema_sha256": hashlib.sha256(
                        json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
                            "utf-8"
                        )
                    ).hexdigest(),
                    "deferred": tool.get("defer_loading") is True,
                    "strict": tool.get("strict") is True,
                    "private_schema": isinstance(schema.get("properties"), dict)
                    and "nomos" in schema["properties"],
                    "private_required": isinstance(schema.get("required"), list)
                    and "nomos" in schema["required"],
                }
            )
        return {
            "offer": tools,
            "stream": body.get("stream") is True,
            "repair_attempt": any(isinstance(block, str) and CORRECTION_PREFIX in block for block in blocks),
        }
    except (TypeError, ValueError, AttributeError, RecursionError):
        return {"offer": [], "stream": False, "repair_attempt": None}


class ResponseMetadata:
    """Process SSE one line at a time and retain only metadata after each tool block closes."""

    def __init__(self, metadata, enabled):
        self.enabled = enabled
        self.stream = metadata["stream"]
        self.names = {tool["name"] for tool in metadata["offer"]}
        self.buffer = bytearray()
        self.pending = {}
        self.calls = []
        self.complete = False

    def _call(self, block):
        return {
            "name": block["name"] if block.get("name") in self.names else None,
            "private_field": isinstance(block.get("input"), dict) and "nomos" in block["input"],
        }

    def _event(self, event):
        kind = event.get("type")
        index = event.get("index")
        if kind == "content_block_start" and event["content_block"].get("type") == "tool_use":
            if len(self.calls) >= 64:
                raise ValueError("metadata limit")
            row = self._call(event["content_block"])
            self.calls.append(row)
            self.pending[index] = (row, bytearray())
        elif kind == "content_block_delta" and index in self.pending:
            delta = event["delta"]
            if delta.get("type") == "input_json_delta":
                buffer = self.pending[index][1]
                buffer.extend(delta["partial_json"].encode())
                if sum(len(buf) for _, buf in self.pending.values()) > MAX_RESPONSE_BYTES:
                    raise ValueError("metadata limit")
        elif kind == "content_block_stop" and index in self.pending:
            row, buffer = self.pending.pop(index)
            if buffer:
                arguments = json.loads(buffer)
                row["private_field"] = isinstance(arguments, dict) and "nomos" in arguments
        elif kind == "message_stop":
            self.complete = not self.pending

    def feed(self, block):
        if not self.enabled:
            return
        try:
            self.buffer.extend(block)
            if len(self.buffer) > MAX_RESPONSE_BYTES:
                raise ValueError("metadata limit")
            if self.stream:
                while (pos := self.buffer.find(b"\n")) >= 0:
                    line = self.buffer[:pos]
                    del self.buffer[: pos + 1]
                    if line.startswith(b"data:"):
                        self._event(json.loads(line[5:]))
        except (AttributeError, KeyError, ValueError, TypeError, RecursionError):
            self.enabled = False
            self.pending.clear()
            self.buffer.clear()

    def result(self):
        if self.enabled and not self.stream:
            try:
                blocks = json.loads(self.buffer)["content"]
                self.calls = [self._call(block) for block in blocks if block.get("type") == "tool_use"]
                self.complete = True
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                self.complete = False
        if self.enabled and self.complete:
            return {"metadata_complete": True, "call_count": len(self.calls), "calls": self.calls}
        return {"metadata_complete": False}
