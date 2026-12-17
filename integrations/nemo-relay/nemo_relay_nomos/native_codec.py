# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Parsed provider JSON translation. Raw HTTP decoding belongs to Relay."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, cast

from .llm_request import MAX_CITATIONS, intent_problems, nomos_field
from .native_contracts import (
    CLAUDE_MAX_CITATIONS,
    RESPONSE_DIAGNOSTICS,
    Api,
    CallKey,
    CapturedCall,
    JsonObject,
    NativeError,
    NativeLimits,
    ProviderFrame,
    RelayPolicy,
    RequestHandle,
    ToolSchema,
)
from .tool_call import canonical_tool_arguments
from .wire import sha256_hex

_TEXT_ONLY_STOPS = ("refusal", "max_tokens", "model_context_window_exceeded")


def refuse(code: str = "unsupported_provider_response", *, detail: str | None = None) -> NativeError:
    category = detail or code
    if category not in RESPONSE_DIAGNOSTICS:
        category = "native_capture_failed"
    error = NativeError(code, "not_executed", f"Native response refused before release ({category}).")
    error.diagnostic = category
    return error


def json_bytes(value: Any) -> bytes:
    """Validate decoded JSON, preserving Python number types and Unicode values."""
    nodes = 0

    def check(item: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if depth > 32 or nodes > 10000:
            raise refuse("json_complexity_exceeded")
        if item is None or type(item) in (str, bool, int):
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) in (dict, list):
            if len(item) > 1024:
                raise refuse("json_complexity_exceeded")
            if isinstance(item, dict):
                if any(type(k) is not str for k in item):
                    raise refuse("invalid_json")
                values = item.values()
            else:
                values = item
            for child in values:
                check(child, depth + 1)
            return
        raise refuse("invalid_json")

    try:
        check(value, 0)
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, NativeError):
            raise
        raise refuse("invalid_json") from exc


def strict_arguments(value: Any) -> JsonObject:
    def unique(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise refuse("duplicate_argument_key")
            result[key] = item
        return result

    try:
        if isinstance(value, str):
            if len(value.encode("utf-8")) > 262144:
                raise refuse("tool_arguments_too_large")
            value = json.loads(
                value,
                object_pairs_hook=unique,
                parse_constant=lambda _: (_ for _ in ()).throw(refuse("invalid_json")),
            )
        if type(value) is not dict:
            raise refuse("tool_arguments_not_object")
        json_bytes(value)
        return deepcopy(value)
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, NativeError):
            raise
        raise refuse("invalid_tool_arguments") from exc


def obj(value: Any) -> dict:
    if type(value) is not dict:
        raise refuse()
    return value


def array(value: Any) -> list:
    if type(value) is not list:
        raise refuse()
    return value


def identifier(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 256:
        raise refuse("missing_provider_identity")
    return value


def namespace_members(tool: dict) -> Iterator[tuple[str, dict]]:
    """Validate the Responses MCP namespace before exposing any of its functions."""
    namespace = identifier(tool.get("name"))
    if (
        set(tool) - {"type", "name", "description", "tools"}
        or not re.fullmatch(r"mcp__[a-zA-Z0-9_-]+", namespace)
        or "__" in namespace[5:]
        or ("description" in tool and type(tool["description"]) is not str)
    ):
        raise refuse("unsupported_tool_schema")
    members = array(tool.get("tools"))
    if not members:
        raise refuse("unsupported_tool_schema")
    for member in members:
        member = obj(member)
        name = identifier(member.get("name"))
        qualified = identifier(f"{namespace}__{name}")
        if (
            member.get("type") != "function"
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", name)
            or qualified.split("__") != ["mcp", namespace[5:], name]
            or "namespace" in member
        ):
            raise refuse("unsupported_tool_schema")
        yield qualified, member


def _offered_tools(api: Api, tools: list) -> Iterator[tuple[str | None, str | None, dict]]:
    offer_names = set()
    for tool in tools:
        tool = obj(tool)
        if api == "openai_responses":
            offered_name = identifier(tool.get("name"))
            if offered_name in offer_names:
                raise refuse("duplicate_tool_schema")
            offer_names.add(offered_name)
            if "namespace" in tool:
                raise refuse("unsupported_tool_schema")
        if api == "openai_responses" and tool.get("type") == "namespace":
            namespace = identifier(tool["name"])
            for qualified, member in namespace_members(tool):
                yield namespace, qualified, member
        else:
            yield None, None, tool


def response_identities(body: dict) -> dict[str, tuple[str | None, str]]:
    """Bind each broker name to the exact provider namespace and local name."""
    result = {}
    for namespace, qualified, member in _offered_tools("openai_responses", array(body.get("tools", []))):
        name = identifier(member.get("name"))
        if (qualified or name) in result:
            raise refuse("duplicate_tool_schema")
        result[qualified or name] = (namespace, name)
    return result


def tool_schema(
    api: Api, tool: JsonObject, policy: RelayPolicy, *, augmented: bool = False, qualified: str | None = None
) -> tuple[str, dict, str]:
    if api == "openai_chat":
        if tool.get("type") != "function":
            raise refuse("unsupported_tool_schema")
        definition, key = obj(tool.get("function")), "parameters"
    elif api == "openai_responses":
        if tool.get("type") != "function":
            raise refuse("unsupported_tool_schema")
        definition, key = tool, "parameters"
    elif api == "anthropic_messages":
        if "type" in tool and tool["type"] != "custom":
            raise refuse("unsupported_tool_schema")
        definition, key = tool, "input_schema"
    else:
        raise refuse("unsupported_provider_api")
    name = qualified or identifier(definition.get("name"))
    if name not in policy.supported_tools or (name in policy.guarded_tools) == (name in policy.control_tools):
        raise refuse("unsupported_native_path")
    schema = obj(definition.get(key))
    if schema.get("type") != "object":
        raise refuse("unsupported_tool_schema")
    props = obj(schema.get("properties", {}))
    required = array(schema.get("required", []))
    if any(type(s) is not str for s in required) or len(set(required)) != len(required):
        raise refuse("unsupported_tool_schema")
    if policy.guarded_tool_names is not None and name in policy.control_tools:
        # This schema belongs entirely to the native tool, including any business
        # input named nomos. No Nomos marker is read from or written to it.
        return name, definition, key
    expected = deepcopy(
        nomos_field(
            policy.evidence_enabled,
            CLAUDE_MAX_CITATIONS if policy.observed_tool_inventory else MAX_CITATIONS,
            require_turn=True,
        )
    )
    if augmented and "nomos" in props:
        token = obj(obj(obj(props["nomos"]).get("properties")).get("turn")).get("const")
        if (
            not isinstance(token, str)
            or len(token) != 35
            or not token.startswith("nt_")
            or any(c not in "0123456789abcdef" for c in token[3:])
        ):
            raise refuse("native_binding_unavailable")
        expected["properties"]["turn"]["const"] = token
    if "nomos" in props and (name not in policy.guarded_tools or props["nomos"] != expected):
        raise refuse("intent_schema_collision")
    if "nomos" in required and "nomos" not in props:
        raise refuse("intent_schema_collision")
    return name, definition, key


def observed_policy(api: Api, body: JsonObject, policy: RelayPolicy) -> RelayPolicy:
    """Derive the local Claude inventory from this specific Messages request."""
    if not policy.observed_tool_inventory:
        return policy
    if api != "anthropic_messages":
        raise refuse("unsupported_provider_api")
    names = tuple(identifier(obj(tool).get("name")) for tool in array(body.get("tools", [])))
    if len(set(names)) != len(names):
        raise refuse("duplicate_tool_schema")
    selected = policy.guarded_tool_names
    guarded = names if selected is None else tuple(name for name in names if name in selected)
    controls = tuple(name for name in names if name not in guarded)
    return replace(policy, supported_tools=names, guarded_tools=guarded, control_tools=controls)


def stock_claude_edit(definition: dict) -> bool:
    """Match only the observed stock Edit contract. Never apply arbitrary schema defaults."""
    if definition.get("name") != "Edit":
        return False
    schema = definition["input_schema"]
    props = schema.get("properties", {})
    strings = {"file_path", "old_string", "new_string"}
    replace_all = props.get("replace_all")
    return (
        set(props) == strings | {"replace_all"}
        and set(schema.get("required", [])) == strings
        and all(isinstance(props[key], dict) and props[key].get("type") == "string" for key in strings)
        and isinstance(replace_all, dict)
        and replace_all.get("type") == "boolean"
        and replace_all.get("default") is False
    )


def project_claude_tool(definition: dict, token: str | None, evidence_enabled: bool) -> dict:
    """Single projection used for guarded observed offers and independent worker verification."""
    tool = deepcopy(definition)
    tool.pop("input_examples", None)
    schema = tool["input_schema"]
    required = schema.setdefault("required", [])
    if stock_claude_edit(tool):
        required.append("replace_all")
    intent = deepcopy(nomos_field(evidence_enabled, CLAUDE_MAX_CITATIONS, require_turn=True))
    if token is not None:
        intent["properties"]["turn"]["const"] = token
    schema.setdefault("properties", {})["nomos"] = intent
    required.append("nomos")
    return tool


def prepare_tools(
    api: Api, body: JsonObject, policy: RelayPolicy, limits: NativeLimits
) -> tuple[tuple[ToolSchema, ...], list[dict]]:
    policy = observed_policy(api, body, policy)
    tools = deepcopy(array(body.get("tools", [])))
    if len(json_bytes(tools)) > limits.schema_bytes:
        raise refuse("schema_size_exceeded")
    clean = []
    names = set()
    for _, qualified, tool in _offered_tools(api, tools):
        name, definition, key = tool_schema(api, tool, policy, qualified=qualified)
        if name in names:
            raise refuse("duplicate_tool_schema")
        names.add(name)
        if policy.guarded_tool_names is not None and name in policy.control_tools:
            clean.append(ToolSchema(name, deepcopy(tool), False))
            continue
        schema = definition[key]
        schema.get("properties", {}).pop("nomos", None)
        if "nomos" in schema.get("required", []):
            schema["required"].remove("nomos")
        if policy.observed_tool_inventory:
            clean.append(ToolSchema(name, deepcopy(tool), True))
            projected = project_claude_tool(tool, None, policy.evidence_enabled)
            tool.clear()
            tool.update(projected)
            continue
        # Pin the original MCP function, including absence of optional schema fields.
        pinned = deepcopy({**tool, "name": name}) if qualified else None
        schema.setdefault("properties", {})
        schema.setdefault("required", [])
        guarded = name in policy.guarded_tools
        clean.append(ToolSchema(name, pinned if pinned is not None else deepcopy(tool), guarded))
        if guarded:
            schema["properties"]["nomos"] = deepcopy(nomos_field(policy.evidence_enabled, require_turn=True))
            schema["required"].append("nomos")
    if len(json_bytes(tools)) > limits.schema_bytes:
        raise refuse("schema_size_exceeded")
    return tuple(clean), tools


def schema_inventory(
    api: Api, body: JsonObject, policy: RelayPolicy, *, augmented: bool = False
) -> tuple[ToolSchema, ...]:
    policy = observed_policy(api, body, policy)
    result = []
    names = set()
    for _, qualified, tool in _offered_tools(api, array(body.get("tools", []))):
        name, definition, key = tool_schema(api, tool, policy, augmented=augmented, qualified=qualified)
        if name in names:
            raise refuse("duplicate_tool_schema")
        names.add(name)
        if (
            not augmented
            and (policy.guarded_tool_names is None or name in policy.guarded_tools)
            and "nomos" in obj(definition[key]).get("properties", {})
        ):
            raise refuse("intent_schema_collision")
        result.append(
            ToolSchema(
                name, deepcopy({**tool, "name": name} if qualified else tool), name in policy.guarded_tools
            )
        )
    if not policy.observed_tool_inventory and not any(schema.guarded for schema in result):
        raise refuse("native_binding_unavailable")
    return tuple(result)


def bind_schema_token(api: Api, body: JsonObject, policy: RelayPolicy, token: str) -> None:
    policy = observed_policy(api, body, policy)
    for _, qualified, tool in _offered_tools(api, array(body.get("tools", []))):
        name, definition, key = tool_schema(api, tool, policy, qualified=qualified)
        if name in policy.guarded_tools:
            definition[key]["properties"]["nomos"]["properties"]["turn"]["const"] = token


@dataclass
class _Call:
    name: str
    alias: str
    fragments: list[tuple[dict, str]] = field(default_factory=list)
    copies: list[tuple[dict, str]] = field(default_factory=list)
    placeholder: list[tuple[dict, str]] = field(default_factory=list)
    raw: str = ""
    closed: bool = False


class ResponseCodec:
    """One response's local reconstruction state; nothing is released by this codec."""

    def __init__(
        self,
        request: RequestHandle,
        api: Api,
        policy: RelayPolicy,
        limits: NativeLimits,
        response_tools: dict[str, tuple[str | None, str]] | None = None,
        *,
        stock_edit: bool = False,
    ):
        if api not in policy.allowed_apis:
            raise refuse("unsupported_provider_api")
        self.request, self.api, self.policy, self.limits = request, api, policy, limits
        self.response_tools = response_tools
        self.response_id = ""
        self.calls: dict[Any, _Call] = {}
        self.business_proposals: list[tuple[str, bytes]] = []
        self.completed = False
        self.chat_choices: set[int] = set()
        self.chat_finished: set[int] = set()
        self.blocks: dict[int, str] = {}
        self._response_positions: dict[int, str] = {}
        self.block_stopped: set[int] = set()
        self.stop_reason: str | None = None
        self.stock_edit = stock_edit

    def _claude_terminal(self, reason: Any) -> None:
        if reason not in (*_TEXT_ONLY_STOPS, "end_turn", "tool_use", "stop_sequence"):
            raise refuse(
                "provider_incomplete", detail="unsupported_stop_reason" if reason is not None else None
            )
        if reason in _TEXT_ONLY_STOPS and (
            self.calls or not self.response_id or set(self.blocks) != self.block_stopped
        ):
            raise refuse("provider_incomplete")
        if self.policy.observed_tool_inventory:
            if self.stop_reason is not None or set(self.blocks) != self.block_stopped:
                raise refuse("provider_event_conflict")
            if bool(self.calls) != (reason == "tool_use"):
                raise refuse("provider_incomplete")
        self.stop_reason = reason

    def identity(self, value: Any) -> None:
        response_id = identifier(value)
        if self.response_id and self.response_id != response_id:
            raise refuse("provider_identity_conflict")
        self.response_id = response_id

    def add(self, key: Any, name: Any, alias: Any) -> _Call:
        name, alias = identifier(name), identifier(alias)
        if name not in self.policy.supported_tools or (name in self.policy.guarded_tools) == (
            name in self.policy.control_tools
        ):
            raise refuse("unsupported_native_path")
        if key in self.calls:
            call = self.calls[key]
            if (call.name, call.alias) != (name, alias):
                raise refuse("provider_identity_conflict")
            return call
        if any(c.alias == alias for c in self.calls.values()):
            raise refuse("provider_identity_conflict")
        if len(self.calls) >= self.limits.calls_per_response:
            raise refuse("response_call_limit")
        call = self.calls[key] = _Call(name, alias)
        return call

    def complete(self, body: JsonObject) -> None:
        self.identity(body.get("id"))
        if self.api == "openai_chat":
            for choice in array(body.get("choices")):
                choice = obj(choice)
                if choice.get("finish_reason") not in ("tool_calls", "stop"):
                    raise refuse("provider_incomplete")
                message = obj(choice.get("message"))
                if "function_call" in message:
                    raise refuse()
                for item in array(message.get("tool_calls", [])):
                    self.chat_item(obj(item), (choice.get("index", 0), obj(item).get("id")), False)
        elif self.api == "openai_responses":
            if body.get("status") != "completed":
                raise refuse("provider_incomplete")
            for item in array(body.get("output")):
                self.responses_item(obj(item), False)
        else:
            if body.get("type") != "message":
                raise refuse("provider_incomplete")
            for i, item in enumerate(array(body.get("content"))):
                item = obj(item)
                kind = item.get("type")
                if kind == "tool_use":
                    call = self.add(i, item.get("name"), item.get("id"))
                    call.copies.append((item, "input"))
                elif kind not in ("text", "thinking", "redacted_thinking"):
                    raise refuse()
            self._claude_terminal(body.get("stop_reason"))
        self.completed = True

    def chat_item(self, item: dict, key: Any, delta: bool) -> None:
        if item.get("type", "function") != "function":
            raise refuse()
        fn = obj(item.get("function"))
        if key not in self.calls:
            call = self.add(key, fn.get("name"), item.get("id"))
        else:
            call = self.calls[key]
            if "id" in item and item["id"] != call.alias or "name" in fn and fn["name"] != call.name:
                raise refuse("provider_identity_conflict")
        if "arguments" in fn:
            if delta:
                if not isinstance(fn["arguments"], str) or call.closed:
                    raise refuse()
                call.raw += fn["arguments"]
                call.fragments.append((fn, "arguments"))
            else:
                call.copies.append((fn, "arguments"))

    def responses_item(self, item: dict, placeholder: bool) -> None:
        kind = item.get("type")
        if kind == "function_call":
            name = identifier(item.get("name"))
            namespace = identifier(item["namespace"]) if "namespace" in item else None
            qualified = name if namespace is None else f"{namespace}__{name}"
            if self.response_tools is None:
                if namespace is not None:
                    raise refuse("unsupported_native_path")
            elif self.response_tools.get(qualified) != (namespace, name):
                raise refuse("provider_identity_conflict")
            call = self.add(identifier(item.get("id")), qualified, item.get("call_id"))
            if "arguments" in item:
                if placeholder and item["arguments"] in ("", "{}"):
                    call.placeholder.append((item, "arguments"))
                else:
                    call.copies.append((item, "arguments"))
        elif kind not in ("message", "reasoning"):
            raise refuse()

    def frame(self, frame: ProviderFrame) -> None:
        body, event = frame.body, frame.event
        if frame.api != self.api or self.completed:
            raise refuse("provider_event_conflict")
        if self.api == "openai_chat":
            if event != "chunk":
                raise refuse("unsupported_provider_event")
            self.identity(body.get("id"))
            for choice in array(body.get("choices")):
                choice = obj(choice)
                index = choice.get("index")
                if type(index) is not int or index < 0 or index in self.chat_finished:
                    raise refuse()
                self.chat_choices.add(index)
                delta = obj(choice.get("delta", {}))
                if "function_call" in delta:
                    raise refuse()
                for item in array(delta.get("tool_calls", [])):
                    item = obj(item)
                    tool_index = item.get("index")
                    if type(tool_index) is not int or tool_index < 0:
                        raise refuse()
                    self.chat_item(item, (index, tool_index), True)
                if "message" in choice:
                    for item in array(obj(choice["message"]).get("tool_calls", [])):
                        item = obj(item)
                        matches = [
                            key
                            for key, c in self.calls.items()
                            if key[0] == index and c.alias == item.get("id")
                        ]
                        if len(matches) != 1:
                            raise refuse("provider_identity_conflict")
                        self.chat_item(item, matches[0], False)
                finish = choice.get("finish_reason")
                if finish is not None:
                    if finish not in ("tool_calls", "stop"):
                        raise refuse("provider_incomplete")
                    self.chat_finished.add(index)
            return
        if self.api == "openai_responses":
            self.responses_frame(event, body)
        else:
            self.anthropic_frame(event, body)

    def response_position(self, body: dict, item: dict | None = None) -> str | None:
        item_id = item.get("id") if item is not None else body.get("item_id")
        index = body.get("output_index")
        if index is not None:
            if type(index) is not int or index < 0:
                raise refuse("provider_identity_conflict")
            if item_id is None:
                item_id = self._response_positions.get(index)
            item_id = identifier(item_id)
            if index in self._response_positions and self._response_positions[index] != item_id:
                raise refuse("provider_identity_conflict")
            if any(prior != index and value == item_id for prior, value in self._response_positions.items()):
                raise refuse("provider_identity_conflict")
            self._response_positions[index] = item_id
        return item_id

    def check_argument_identity(self, body: dict, call: _Call) -> None:
        namespace, name = (self.response_tools or {}).get(call.name, (None, call.name))
        if (
            ("name" in body and body["name"] != name)
            or ("namespace" in body and body["namespace"] != namespace)
            or ("call_id" in body and body["call_id"] != call.alias)
        ):
            raise refuse("provider_identity_conflict")

    def responses_frame(self, event: str, body: dict) -> None:
        if body.get("type", event) != event:
            raise refuse("provider_event_conflict")
        if event in ("response.created", "response.in_progress"):
            snapshot = obj(body.get("response"))
            self.identity(snapshot.get("id"))
            if array(snapshot.get("output", [])):
                raise refuse("unsupported_provider_response")
        elif event == "response.output_item.added":
            item = obj(body.get("item"))
            self.response_position(body, item)
            self.responses_item(item, True)
        elif event == "response.function_call_arguments.delta":
            call = self.calls.get(self.response_position(body))
            if call is None or call.closed or not isinstance(body.get("delta"), str):
                raise refuse()
            self.check_argument_identity(body, call)
            call.raw += body["delta"]
            call.fragments.append((body, "delta"))
        elif event == "response.function_call_arguments.done":
            call = self.calls.get(self.response_position(body))
            if call is None or call.closed:
                raise refuse()
            self.check_argument_identity(body, call)
            call.copies.append((body, "arguments"))
            call.closed = True
        elif event == "response.output_item.done":
            item = obj(body.get("item"))
            self.response_position(body, item)
            self.responses_item(item, False)
        elif event == "response.completed":
            response = obj(body.get("response"))
            self.identity(response.get("id"))
            if response.get("status") != "completed":
                raise refuse("provider_incomplete")
            for item in array(response.get("output", [])):
                self.responses_item(obj(item), False)
            self.completed = True
        elif event in (
            "response.output_text.delta",
            "response.output_text.done",
            "response.refusal.delta",
            "response.refusal.done",
            "response.content_part.added",
            "response.content_part.done",
            "response.reasoning_summary_part.added",
            "response.reasoning_summary_part.done",
            "response.reasoning_summary_text.delta",
            "response.reasoning_summary_text.done",
        ):
            pass
        else:
            raise refuse("unsupported_provider_event")

    def anthropic_frame(self, event: str, body: dict) -> None:
        if self.policy.observed_tool_inventory:
            if not self.response_id and event not in ("message_start", "ping"):
                raise refuse("provider_event_conflict")
            if self.response_id and event == "message_start":
                raise refuse("provider_event_conflict")
            if self.stop_reason is not None and event not in ("message_stop", "message_delta", "ping"):
                raise refuse("provider_event_conflict")
            if body.get("stop_reason") is not None:
                # Streaming stop reasons belong only to message_delta.delta.
                raise refuse("provider_event_conflict")
        elif self.stop_reason in _TEXT_ONLY_STOPS and event not in ("message_stop", "ping"):
            raise refuse("provider_event_conflict")
        if body.get("type", event) != event:
            raise refuse("provider_event_conflict")
        if event == "message_start":
            message = obj(body.get("message"))
            if self.policy.observed_tool_inventory and message.get("stop_reason") is not None:
                raise refuse("provider_event_conflict")
            self.identity(message.get("id"))
            if message.get("content", []) != []:
                raise refuse()
        elif event == "content_block_start":
            index = body.get("index")
            block = obj(body.get("content_block"))
            kind = block.get("type")
            if type(index) is not int or index < 0 or index in self.blocks:
                raise refuse()
            if kind not in ("tool_use", "text", "thinking", "redacted_thinking"):
                raise refuse(detail="invalid_content_block_type")
            self.blocks[index] = kind
            if kind == "tool_use":
                call = self.add(index, block.get("name"), block.get("id"))
                if block.get("input") == {}:
                    call.placeholder.append((block, "input"))
                else:
                    call.copies.append((block, "input"))
        elif event == "content_block_delta":
            index = body.get("index")
            delta = obj(body.get("delta"))
            kind = delta.get("type")
            block_type = self.blocks.get(index)
            if index in self.block_stopped or block_type is None:
                raise refuse()
            allowed = {
                "text": ("text_delta",),
                "tool_use": ("input_json_delta",),
                "thinking": ("thinking_delta", "signature_delta"),
                "redacted_thinking": (),
            }
            if kind not in allowed[block_type]:
                raise refuse(detail="invalid_content_delta_type")
            if kind == "input_json_delta":
                call = self.calls[index]
                if not isinstance(delta.get("partial_json"), str):
                    raise refuse()
                call.raw += delta["partial_json"]
                call.fragments.append((delta, "partial_json"))
        elif event == "content_block_stop":
            index = body.get("index")
            if type(index) is not int or index not in self.blocks or index in self.block_stopped:
                raise refuse()
            self.block_stopped.add(index)
        elif event == "message_delta":
            delta = obj(body.get("delta"))
            stop_reason = delta.get("stop_reason")
            if stop_reason is not None:
                self._claude_terminal(stop_reason)
        elif event == "message_stop":
            if set(self.blocks) != self.block_stopped or (
                self.policy.observed_tool_inventory and self.stop_reason is None
            ):
                raise refuse("provider_incomplete")
            self.completed = True
        elif event != "ping":
            raise refuse("unsupported_provider_event")

    def finish(
        self,
        digest: str,
        streaming: bool,
        *,
        bind_claude_turn: bool = False,
        held: tuple[tuple[str, bytes], ...] = (),
    ) -> tuple[CapturedCall, ...]:
        observed = (
            bind_claude_turn and self.api == "anthropic_messages" and self.policy.observed_tool_inventory
        )
        if streaming and self.api == "openai_chat":
            self.completed = bool(self.chat_choices) and self.chat_choices == self.chat_finished
        if not self.completed or not self.response_id:
            raise refuse("provider_incomplete")
        captures = []
        intent_error = None
        for call in self.calls.values():
            representations = [strict_arguments(parent.get(key)) for parent, key in call.copies]
            if call.fragments:
                representations.insert(0, strict_arguments(call.raw))
            if not representations:
                representations = [strict_arguments(parent.get(key)) for parent, key in call.placeholder]
            if not representations:
                raise refuse("missing_tool_arguments")
            # Compare normative exact-number business/intent bytes, independent of object key order.
            comparison = json.dumps(
                representations[0], sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            if any(
                json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                != comparison
                for value in representations[1:]
            ):
                raise refuse("provider_arguments_conflict")
            args = representations[0]
            if call.name in self.policy.guarded_tools:
                private = args.pop("nomos", None)
                if observed and isinstance(private, dict):
                    # Only H2's bound continuation supplies an omitted private turn.
                    # An explicit mismatch still fails the normal validation below.
                    private.setdefault("turn", self.request.turn_token)
                    if len(held) == len(self.calls) == 1 and call.name == held[0][0]:
                        # Never merge a model-authored partial replacement. A legacy
                        # complete reply must independently match the original bytes.
                        if self.stock_edit and call.name == "Edit":
                            if set(args) == {"replace_all"}:
                                args = {**json.loads(held[0][1]), "replace_all": args["replace_all"]}
                        elif not args:
                            args = json.loads(held[0][1])
                if private is None:
                    intent_error = refuse("invalid_native_intent", detail="intent_missing")
                elif intent_problems(
                    private,
                    evidence=self.policy.evidence_enabled,
                    require_turn=True,
                    citations=CLAUDE_MAX_CITATIONS if self.policy.observed_tool_inventory else MAX_CITATIONS,
                ):
                    evidence = private.get("evidence") if isinstance(private, dict) else None
                    duplicate = (
                        self.policy.observed_tool_inventory
                        and isinstance(evidence, list)
                        and all(isinstance(eid, str) for eid in evidence)
                        and len(evidence) != len(set(evidence))
                    )
                    intent_error = refuse(
                        "invalid_native_intent", detail="evidence_duplicate" if duplicate else None
                    )
                elif cast(JsonObject, private)["turn"] != self.request.turn_token:
                    intent_error = refuse("invalid_native_intent", detail="intent_turn_mismatch")
                else:
                    captures.append(
                        CapturedCall(
                            CallKey(self.request.binding, self.response_id, call.alias),
                            self.request,
                            call.name,
                            args,
                            cast(JsonObject, private),
                            digest,
                            call.alias,
                        )
                    )
            elif self.policy.guarded_tool_names is None and "nomos" in args:
                raise refuse("unexpected_native_intent")
            comparison_args = args
            if self.stock_edit and call.name == "Edit":
                if "replace_all" not in args:
                    # Only the comparison target gains a default. Nothing can be
                    # captured until a fresh model call explicitly supplies false.
                    comparison_args = {**args, "replace_all": False}
                    intent_error = refuse("invalid_native_intent", detail="edit_replace_all_missing")
                elif type(args["replace_all"]) is not bool:
                    raise refuse("invalid_tool_arguments")
            try:
                business = canonical_tool_arguments(comparison_args)
            except ValueError as exc:
                raise refuse("invalid_tool_arguments") from exc
            if self.policy.observed_tool_inventory:
                self.business_proposals.append((call.name, business))
            if self.policy.guarded_tool_names is not None and call.name in self.policy.control_tools:
                # The caller owns its complete input, including the original split
                # across stream deltas. Its bytes are used only to compare a mixed retry.
                continue
            cleaned = json_bytes(args).decode("utf-8")
            for i, (parent, key) in enumerate(call.fragments):
                parent[key] = cleaned if i == 0 else ""
            for parent, key in call.copies:
                parent[key] = deepcopy(args) if self.api == "anthropic_messages" else cleaned
            for parent, key in call.placeholder:
                if self.api == "anthropic_messages":
                    parent[key] = {} if call.fragments else deepcopy(args)
                else:
                    parent[key] = "" if call.fragments else cleaned
        # Only a structurally valid complete batch can be corrected. A malformed
        # sibling is a protocol error even if an earlier call omitted its intent.
        if intent_error is not None:
            raise intent_error
        return tuple(captures)


def source_digest(frames: list[ProviderFrame]) -> str:
    return sha256_hex(b"".join(json_bytes({"event": f.event, "body": f.body}) for f in frames))
