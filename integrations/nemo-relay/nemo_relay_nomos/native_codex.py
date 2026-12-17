# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pinned Codex cooperative hooks. The native runtime remains the executor.

Explicit deny replies work when the hook runs. Codex 0.166.0 can fail open on
hook infrastructure failure and does not bind final dispatch input. Consequently
this module never enables an enforced profile or attests independent effects.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import time
import types
from collections.abc import Iterator, Sequence
from dataclasses import asdict, fields, is_dataclass, replace
from pathlib import Path
from typing import Any, Literal, Union, cast, get_args, get_origin, get_type_hints
from uuid import UUID, uuid4

from .native_contracts import (
    BrokerPort,
    CallKey,
    CapabilityReport,
    ClaimReceipt,
    EffectiveConfig,
    ExcludedToolOffer,
    GateDecision,
    HookBinding,
    HookReply,
    InvocationBinding,
    IsolationEvidence,
    JsonObject,
    JsonValue,
    LaunchSpec,
    NativeConfiguration,
    NativeError,
    NativeInvocation,
    NativeKey,
    NativeLimits,
    NativeObservation,
    NativeToolBinding,
    ObservationReceipt,
    RequestBinding,
    RuntimeManifest,
)
from .native_rpc import BrokerClient, require_native_host
from .values import checked_excluded_offers, resolve

# A post hook receives the CLI's full result, while the broker receives a bounded preview.
_MAX_POST_HOOK_INPUT_BYTES = 2 * 1024 * 1024


def _error(code: str = "invalid_native_configuration") -> NativeError:
    return NativeError(code, "not_executed", "Native Codex governance input could not be verified.")


def _dump(value: Any, *, ensure_ascii: bool = True) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii, allow_nan=False
    )


def _check_json(value: Any, remaining: int, *, allow_unrepresentable: bool = False) -> bool:
    """Validate JSON and charge its compact UTF-8 bytes without recursing into oversized results."""
    nodes = 0
    representable = True
    active: set[int] = set()
    stack: list[tuple[int, Iterator[Any]]] = [(0, iter((value,)))]

    def string_size(value: str) -> int:
        if len(value) > remaining:
            raise _error("native_payload_too_large")
        return len(_dump(value, ensure_ascii=False).encode())

    while stack:
        owner, children = stack[-1]
        try:
            item = next(children)
        except StopIteration:
            stack.pop()
            active.discard(owner)
            continue
        nodes += 1
        collection = type(item) in (dict, list)
        if len(stack) - 1 > 32 or nodes > 10000 or (collection and len(item) > 1024):
            if not allow_unrepresentable:
                raise _error()
            representable = False
        if collection:
            remaining -= 2 + max(0, len(item) - 1)  # braces/brackets and commas
            if id(item) in active:
                raise _error()
            active.add(id(item))
            if isinstance(item, dict):
                for key in item:
                    if type(key) is not str:
                        raise _error()
                    remaining -= string_size(key) + 1  # quoted key and colon
                stack.append((id(item), iter(item.values())))
            else:
                stack.append((id(item), iter(item)))
        elif type(item) is str:
            remaining -= string_size(item)
        elif item is None or type(item) is bool:
            remaining -= 5 if item is False else 4  # false, true, null
        elif (type(item) is int and -(10**640) < item < 10**640) or (
            type(item) is float and math.isfinite(item)
        ):
            remaining -= len(str(item))
        else:
            raise _error()
        if remaining < 0:
            raise _error("native_payload_too_large")
    return representable


def _json(value: Any, maximum: int = 1048576, *, ensure_ascii: bool = True) -> str:
    _check_json(value, maximum)
    text = _dump(value, ensure_ascii=ensure_ascii)
    if len(text.encode()) > maximum:
        raise _error("native_payload_too_large")
    return text


def _parse_object(text: str) -> JsonObject:
    def unique(pairs: list[tuple[str, JsonValue]]) -> JsonObject:
        result: JsonObject = {}
        for key, value in pairs:
            if key in result:
                raise _error()
            result[key] = value
        return result

    value = json.loads(text, object_pairs_hook=unique)
    if type(value) is not dict:
        raise _error()
    return value


def _load(text: str) -> JsonObject:
    value = _parse_object(text)
    _json(value)
    return value


def _wire(value: Any) -> JsonObject:
    return _load(json.dumps(asdict(value), allow_nan=False))


def _text(value: Any) -> str:
    if type(value) is not str or not value.strip() or len(value) > 4096:
        raise _error()
    return value


def _digest(value: Any) -> str:
    if type(value) is not str or re.fullmatch("[0-9a-f]{64}", value) is None:
        raise _error()
    return value


def _decode(kind: Any, value: Any) -> Any:
    """Validate exact owned DTO records at the untrusted hook/RPC boundary."""
    if kind == JsonObject:
        if type(value) is not dict:
            raise _error()
        return _load(_json(value))
    if kind == JsonValue:
        return json.loads(_json(value))
    if kind is type(None):
        if value is not None:
            raise _error()
        return None
    origin, args = get_origin(kind), get_args(kind)
    if origin in (Union, types.UnionType):
        for option in args:
            try:
                return _decode(option, value)
            except NativeError:
                pass
        raise _error()
    if origin is dict:
        if type(value) is not dict:
            raise _error()
        return _load(_json(value))
    if origin is Literal:
        if not any(type(value) is type(option) and value == option for option in args):
            raise _error()
        return value
    if origin is tuple:
        if type(value) is not list:
            raise _error()
        return tuple(_decode(args[0], item) for item in value)
    if is_dataclass(kind):
        if kind is HookBinding and type(value) is dict:
            # Existing manifests predate the Claude-only per-request inventory option.
            if (
                value.get("observed_tool_inventory", False) is not False
                or value.get("guarded_tool_names") is not None
            ):
                raise _error("unsupported_runtime_capability")
            value = {**value, "observed_tool_inventory": False, "guarded_tool_names": None}
        if type(value) is not dict or set(value) != {field.name for field in fields(kind)}:
            raise _error()
        hints = get_type_hints(kind)
        return cast(Any, kind)(**{name: _decode(hints[name], item) for name, item in value.items()})
    if kind is str:
        return _text(value)
    if kind in (bool, int, float):
        if type(value) is not kind:
            raise _error()
        return value
    raise _error()


def _inner(reply: Any, name: str, kind: Any) -> Any:
    if type(reply) is not dict or set(reply) != {name}:
        raise _error("invalid_broker_reply")
    return _decode(kind, reply[name])


def _observation_record(
    call: CallKey, native: NativeKey, claim_id: str, outcome: Literal["success", "failure", "unknown"]
) -> JsonObject:
    source = "codex.PostToolUse"
    event_id = hashlib.sha256(_json({"native": _wire(native), "source": source}).encode()).hexdigest()
    observation = NativeObservation(
        call,
        native,
        claim_id,
        event_id,
        source,
        outcome,
        "hook_json",
        b"",
        False,
        False,
        None,
        "terminal",
        None,
    )
    record = asdict(observation)
    record.pop("captured")
    record["captured_base64"] = ""
    return record


def _minimum_report(binding: HookBinding, deadline: float = 1.0) -> JsonObject:
    # Request, provider and claim IDs are assigned later. Check the smallest possible ones now.
    call = CallKey(RequestBinding(binding.session, "x", "x", "x"), "x", "x")
    native = NativeKey(binding.session, "x", "0" * 32)
    return {"observation": _observation_record(call, native, "x", "success"), "deadline": deadline}


def _binding(binding: HookBinding) -> None:
    _decode(HookBinding, _wire(binding))
    if binding.profile != "native-codex-0.166-cooperative-v1" or binding.runtime.version != "0.166.0":
        raise _error("unsupported_runtime_capability")
    _digest(binding.runtime.executable_sha256)
    _digest(binding.effective_config_sha256)
    defaults = asdict(NativeLimits())
    for name, value in asdict(binding.limits).items():
        if not 0 < value <= defaults[name]:
            raise _error()
    if len(_json(_minimum_report(binding)).encode()) > binding.limits.rpc_bytes:
        raise _error()
    if not binding.supported_tools or len(set(binding.supported_tools)) != len(binding.supported_tools):
        raise _error()
    if set(binding.supported_tools) != {tool.provider_name for tool in binding.tool_bindings}:
        raise _error()
    if len({tool.native_name for tool in binding.tool_bindings}) != len(binding.tool_bindings):
        raise _error()
    for tool in binding.tool_bindings:
        _tool(tool)


def _scratch(value: Any, root: Path | None = None) -> Path:
    text = _text(value)
    path = Path(text)
    if (
        not path.is_absolute()
        or path == Path("/")
        or text.startswith("//")
        or "\x00" in text
        or ".." in path.parts
        or str(path) != text
        or (root is not None and not path.is_relative_to(root))
    ):
        raise _error()
    return path


def _tool(tool: NativeToolBinding) -> None:
    # Shell projection loses business fields in the pinned native Bash event.
    if not tool.native_name.startswith("mcp__") or not tool.provider_name.startswith("mcp__"):
        raise _error("unsupported_native_path")
    _digest(tool.schema_sha256)
    _digest(tool.context.schema_sha256)
    _digest(tool.context.policy_sha256)
    _digest(tool.context.environment_policy_sha256)
    _scratch(tool.context.cwd)
    if (
        tool.argument_projection != "identity"
        or tool.context.pty
        or tool.context.background
        or tool.context.stdin_mode != "none"
        or tool.context.shell_argv
        or tool.context.schema_sha256 != tool.schema_sha256
    ):
        raise _error("unsupported_native_path")


def _event(event: JsonObject, binding: HookBinding, post: bool) -> NativeToolBinding:
    _binding(binding)
    if not post:
        _json(event, binding.limits.rpc_bytes)
    required = {"hook_event_name", "session_id", "cwd", "tool_name", "tool_input", "tool_use_id", "turn_id"}
    optional = {
        "agent_id",
        "transcript_path",
        "prompt_id",
        "permission_mode",
        "effort",
        "model",
        "duration_ms",
    }
    if post:
        required.add("tool_response")
    if not required <= event.keys() or set(event) - required - optional:
        raise _error("unsupported_native_path")
    for name in required - {"tool_input", "tool_response"}:
        _text(event[name])
    for name in optional & event.keys() - {"duration_ms"}:
        if name != "transcript_path" or event[name] is not None:
            _text(event[name])
    duration = event.get("duration_ms", 0)
    if type(duration) not in (int, float) or cast(float, duration) < 0:
        raise _error()
    if (
        event["hook_event_name"] != ("PostToolUse" if post else "PreToolUse")
        or event["session_id"] != binding.session.native_session_id
        or event.get("agent_id", binding.session.native_agent_id) != binding.session.native_agent_id
        or type(event["tool_input"]) is not dict
        or "nomos" in event["tool_input"]
    ):
        raise _error("unsupported_native_path")
    tool = next((tool for tool in binding.tool_bindings if tool.native_name == event["tool_name"]), None)
    if tool is None or event["cwd"] != tool.context.cwd:
        raise _error("unsupported_native_path")
    return tool


async def _resolve(event: JsonObject, binding: HookBinding, broker: BrokerPort) -> InvocationBinding:
    reply = await broker.call(
        "native.resolve", {"binding": _wire(binding.session), "native_call_id": event["tool_use_id"]}
    )
    resolved = _inner(reply, "binding", InvocationBinding)
    if resolved.call.request.session != binding.session:
        raise _error("native_identity_mismatch")
    if resolved.native is not None and (
        resolved.native.session != binding.session or resolved.native.native_call_id != event["tool_use_id"]
    ):
        raise _error("native_identity_mismatch")
    return resolved


def _redact(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        secret = {
            "authorization",
            "proxy_authorization",
            "token",
            "access_token",
            "api_key",
            "signing_key",
            "private_key",
            "credential",
            "credentials",
            "writ",
        }
        return {
            key: "[REDACTED]" if key.lower().replace("-", "_") in secret else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _feedback_output(value: JsonObject, maximum: int) -> str:
    # Rendering uses UTF-8; signed/correlated canonical values keep ASCII escaping.
    def render() -> str:
        return _json(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": _json(value, ensure_ascii=False),
                }
            },
            maximum=4 * 1048576,
            ensure_ascii=False,
        )

    output = render()
    if len(output.encode()) <= maximum:
        return output
    value["feedback_truncated"] = True
    prior = value.get("omitted_paths", [])
    omitted: list[JsonValue] = (
        list(prior) if isinstance(prior, list) and all(isinstance(p, str) for p in prior) else ["$"]
    )
    value["omitted_paths"] = omitted

    def mark(path: str) -> None:
        if "$" not in omitted and path not in omitted:
            omitted.append(path)
        if len(omitted) > 8 or len(_json(omitted, ensure_ascii=False).encode()) > max(32, maximum // 8):
            omitted[:] = ["$"]  # Bounded root marker covers every prior and current omission.

    priority = {
        "version": 100,
        "status": 100,
        "execution_status": 100,
        "guarantee_level": 100,
        "code": 100,
        "decision_id": 100,
        "decision_ref": 100,
        "decision": 90,
        "guidance": 90,
        "missing_permissions": 80,
        "retryable": 80,
    }
    leaves: list[tuple[int, str, JsonObject, str]] = []

    def collect(item: JsonObject, path: str, rank: int) -> None:
        for key, child in sorted(item.items()):
            if item is value and key in {"feedback_truncated", "omitted_paths"}:
                continue
            location = path + "/" + key.replace("~", "~0").replace("/", "~1")
            score = max(rank, priority.get(key, 0))
            if item is value and key == "council" and isinstance(child, dict) and child:
                collect(child, location, score)
            else:
                # Nested extensions/arrays are quoted fields. Prune each field as
                # one unit instead of serializing once for every descendant.
                leaves.append((score, location, item, key))

    while True:
        # Recollect after each removal so emptied Council objects can be pruned.
        leaves.clear()
        collect(value, "$", 0)
        if not leaves:
            raise _error("native_payload_too_large")
        _, location, parent, key = min(leaves, key=lambda leaf: leaf[0])
        mark(location)
        child = parent[key]
        if isinstance(child, str):
            # Binary search codepoint boundaries against the complete escaped wrapper.
            low, high = 0, len(child)
            while low < high:
                middle = (low + high + 1) // 2
                parent[key] = child[:middle] + "…"
                if len(render().encode()) <= maximum:
                    low = middle
                else:
                    high = middle - 1
            parent[key] = child[:low] + "…"
            output = render()
            if len(output.encode()) <= maximum:
                return output
        del parent[key]
        output = render()
        if len(output.encode()) <= maximum:
            return output


def _deny(
    binding: HookBinding | None, feedback: JsonObject | None = None, *, post: bool = False
) -> HookReply:
    fallback = (
        "Nomos could not confirm the tool outcome."
        if post
        else "Nomos governance unavailable; action denied."
    )
    maximum = binding.limits.feedback_bytes if binding else 24576
    try:
        if post:
            raise _error()
        value = cast(
            JsonObject,
            _redact(
                feedback
                or {
                    "code": "native_governance_unavailable",
                    "execution_status": "not_executed",
                    "message": fallback,
                }
            ),
        )
        return HookReply(0, _feedback_output(value, maximum), "", "deny")
    except (ValueError, TypeError, RecursionError):
        return HookReply(2, "", fallback[: max(0, maximum)], "deny")


async def codex_pre(event: JsonObject, binding: HookBinding, broker: BrokerPort) -> HookReply:
    """Resolve the exact native ID, ask Nomos and claim once before replying allow."""
    execution_status: Literal["not_executed", "unknown"] = "not_executed"
    try:
        tool = _event(event, binding, False)
        async with asyncio.timeout(binding.limits.rpc_seconds):
            resolved = await _resolve(event, binding, broker)
            if resolved.native is not None or resolved.claim_id is not None:
                if resolved.claim_id is not None:
                    execution_status = "unknown"
                raise _error("native_call_replayed")
            native = NativeKey(binding.session, _text(event["tool_use_id"]), uuid4().hex)
            invocation = NativeInvocation(
                resolved.call,
                native,
                tool.native_name,
                cast(JsonObject, event["tool_input"]),
                replace(tool.context, cwd=_text(event["cwd"])),
            )
            payload = _wire(invocation)
            decision = _inner(
                await broker.call("call.authorize", {"invocation": payload}), "decision", GateDecision
            )
            if decision.status == "denied":
                if decision.permit_id is not None or decision.writ_sha256 is not None:
                    raise _error("invalid_broker_reply")
                return _deny(binding, decision.feedback)
            _text(decision.permit_id)
            _digest(decision.writ_sha256)
            execution_status = "unknown"  # A lost claim response is never retried or assumed unclaimed.
            claim = _inner(
                await broker.call("call.claim", {"permit_id": decision.permit_id, "invocation": payload}),
                "claim",
                ClaimReceipt,
            )
            if (
                claim.call != resolved.call
                or claim.native != native
                or claim.writ_sha256 != decision.writ_sha256
                or claim.boundary != "prehook_claimed"
            ):
                raise _error("invalid_broker_reply")
        # Codex continues its own permission checks when a synchronous pre-hook exits silently.
        return HookReply(0, "", "", "allow")
    except NativeError as exc:
        return _deny(
            binding,
            {
                "code": exc.code,
                "execution_status": "unknown" if execution_status == "unknown" else exc.execution_status,
                "message": "Native Codex governance input could not be verified.",
            },
        )
    except Exception:
        # Service errors must not become native approval or leak credential-bearing diagnostics.
        return _deny(
            binding,
            {
                "code": "native_governance_unavailable",
                "execution_status": execution_status,
                "message": "Nomos governance unavailable; action denied.",
            },
        )


async def codex_post(
    event: JsonObject, binding: HookBinding, broker: BrokerPort, *, deadline: float | None = None
) -> HookReply:
    """Record only the hook-visible observation; never assert independent execution."""
    try:
        _event(event, binding, True)
        response = event["tool_response"]
        # Account for metadata separately, so an over-depth response never
        # reaches a recursive serializer. The placeholder contributes four bytes.
        maximum = _MAX_POST_HOOK_INPUT_BYTES + len(b"null")
        envelope = _json(event | {"tool_response": None}, maximum, ensure_ascii=False)
        representable = _check_json(response, maximum - len(envelope.encode()), allow_unrepresentable=True)
        timeout = binding.limits.rpc_seconds
        if deadline is not None:
            now = time.time()
            if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline <= now:
                raise _error("native_readiness_unavailable")
            timeout = min(timeout, deadline - now)
        async with asyncio.timeout(timeout):
            resolved = await _resolve(event, binding, broker)
            if resolved.native is None or resolved.claim_id is None:
                raise _error("unclaimed_native_result")
            captured = b""
            outcome: Literal["success", "failure", "unknown"] = "unknown"
            if representable:
                # Receipts hash the canonical preview. MCP defaults an omitted isError
                # to false only for a valid CallToolResult.
                from mcp.types import CallToolResult

                captured = _dump(response).encode()
                try:
                    result = CallToolResult.model_validate(response, strict=True)
                    outcome = "failure" if result.isError else "success"
                except ValueError:
                    pass
            record = _observation_record(resolved.call, resolved.native, resolved.claim_id, outcome)
            if not representable:
                record["representation"] = "unrepresentable"
                record["finality"] = "unknown"
            payload: JsonObject = {"observation": record}
            if deadline is not None:
                payload["deadline"] = deadline
            if hasattr(broker, "remaining_request_bytes"):
                remaining = broker.remaining_request_bytes("result.observe", payload)
            else:
                # In-process ports send just the payload.
                remaining = binding.limits.rpc_bytes - len(_json(payload).encode())
            if remaining < 0:
                raise _error("rpc_frame_too_large")
            # Base64 uses four wire bytes per group of up to three input bytes.
            maximum = min(binding.limits.observation_bytes, 3 * (remaining // 4))
            record["truncated"] = len(captured) > maximum
            captured = captured[:maximum]
            record["captured_base64"] = base64.b64encode(captured).decode()
            if deadline is not None and time.time() >= deadline:
                raise _error("native_readiness_unavailable")
            receipt = _inner(await broker.call("result.observe", payload), "receipt", ObservationReceipt)
            if deadline is not None and time.time() >= deadline:
                raise _error("native_readiness_unavailable")
        return HookReply.from_observation(
            receipt,
            captured,
            event="PostToolUse",
            terminal=record["finality"] == "terminal" and outcome in ("success", "failure"),
            feedback_bytes=binding.limits.feedback_bytes,
        )
    except Exception:
        return _deny(binding, post=True)


def _settings(settings: JsonObject, gateway: str) -> bool:
    """Check supported settings; unknown reachable paths stay in the manifest."""
    required = {"model", "model_provider", "web_search", "features", "model_providers"}
    allowed = required | {
        "mcp_servers",
        "approval_policy",
        "sandbox_mode",
        "history",
        "shell_environment_policy",
    }
    if not required <= settings.keys() or set(settings) - allowed:
        return False
    features = settings.get("features")
    providers = settings.get("model_providers")
    if not isinstance(features, dict) or not isinstance(providers, dict):
        return False
    provider = providers.get("nomos_relay")
    if not isinstance(provider, dict):
        return False
    return (
        settings.get("model_provider") == "nomos_relay"
        and settings.get("web_search") == "disabled"
        and features.get("hooks") is True
        and features.get("multi_agent") is False
        and features.get("shell_tool") is False
        and features.get("shell_snapshot") is False
        and provider.get("base_url") == gateway
        and provider.get("wire_api") == "responses"
        and provider.get("requires_openai_auth") is False
        and provider.get("supports_websockets") is False
        and provider.get("request_max_retries") == 0
        and provider.get("stream_max_retries") == 0
    )


def codex_capabilities(
    runtime: RuntimeManifest, config: EffectiveConfig, isolation: IsolationEvidence
) -> CapabilityReport:
    """Describe measured prerequisites without starting a runtime or contacting Council."""
    try:
        _decode(RuntimeManifest, _wire(runtime))
        _decode(EffectiveConfig, _wire(config))
        _decode(IsolationEvidence, _wire(isolation))
        for value in (
            runtime.executable_sha256,
            config.sha256,
            isolation.binary_sha256,
            isolation.config_sha256,
            isolation.trace_sha256,
        ):
            _digest(value)
        if not Path(runtime.executable).is_absolute():
            raise _error()
        scratch_root = _scratch(isolation.scratch_root)
        runtime_dir = _scratch(isolation.runtime_dir)
        if len(str(runtime_dir).encode()) > 90:
            raise _error()
        content = config.content
        keys = {
            "profile",
            "acknowledge_cooperative_limits",
            "runtime_sha256",
            "hook_timeout_seconds",
            "synchronous",
            "on_failure",
            "tool_bindings",
            "unsupported_reachable",
            "relay_gateway_url",
            "relay_registration_digest",
            "native_settings",
        }
        metadata = {"excluded_offers", "excluded_offers_sha256"}
        present = metadata & set(content)
        if present and present != metadata:
            raise _error()
        if set(content) != keys | present or type(content["native_settings"]) is not dict:
            raise _error()
        _text(content["profile"])
        _text(content["relay_gateway_url"])
        _digest(content["runtime_sha256"])
        _digest(content["relay_registration_digest"])
        timeout = content["hook_timeout_seconds"]
        if (
            type(timeout) is not int
            or not 0 <= timeout < 2**64
            or type(content["acknowledge_cooperative_limits"]) is not bool
        ):
            raise _error()
        tools = _decode(tuple[NativeToolBinding, ...], content["tool_bindings"])
        paths = _decode(tuple[str, ...], content["unsupported_reachable"])
        for tool in tools:
            _tool(tool)
            if _scratch(tool.context.cwd) != scratch_root:
                raise _error("unsupported_native_path")
        try:
            exclusions = checked_excluded_offers(
                _decode(tuple[ExcludedToolOffer, ...], content.get("excluded_offers", []))
            )
        except (ValueError, TypeError, UnicodeError) as exc:
            raise _error() from exc
        if present and (
            not exclusions
            or content["profile"] != "native-codex-0.166-cooperative-v1"
            or _digest(content["excluded_offers_sha256"])
            != hashlib.sha256(_json([asdict(row) for row in exclusions]).encode()).hexdigest()
            or {row.name for row in exclusions}
            & {name for tool in tools for name in (tool.provider_name, tool.native_name)}
        ):
            raise _error()
        inventory = tuple(tool.provider_name for tool in tools)
        unique = len(set(inventory)) == len(inventory) and len({t.native_name for t in tools}) == len(tools)
        config_match = (
            hashlib.sha256(_json(content).encode()).hexdigest() == config.sha256
            and isolation.config_sha256 == config.sha256
            and content["runtime_sha256"] == runtime.executable_sha256
            and isolation.binary_sha256 == runtime.executable_sha256
        )
        pinned = (
            runtime.version == "0.166.0"
            and runtime.platform == "linux"
            and content["profile"] == "native-codex-0.166-cooperative-v1"
            and content["acknowledge_cooperative_limits"] is True
            and config_match
        )
        inventory_ok = (
            bool(tools)
            and unique
            and inventory == config.tool_inventory
            and paths == config.unsupported_reachable
        )
        native_settings = content["native_settings"]
        settings_ok = _settings(native_settings, str(content["relay_gateway_url"]))
        hook_ok = (
            settings_ok
            and content["synchronous"] is True
            and timeout >= 20
            and content["on_failure"] == "runtime_cooperative"
        )
        predicates: dict[str, Literal["verified", "unsupported", "unknown"]] = {
            "scratch_path_conformance": "verified" if pinned and isolation.verified else "unknown",
            "native_id_mapping": "verified" if pinned and inventory_ok else "unknown",
            "json_schema_inventory": "verified" if pinned and inventory_ok and settings_ok else "unknown",
            "managed_relay_capture": "verified" if pinned and settings_ok else "unknown",
            "synchronous_hook": "verified" if pinned and hook_ok else "unknown",
            "strict_broker_reply": "verified",
            "failure_is_denial": "unsupported",
            "final_input_binding": "unsupported",
            "protected_origin": "unsupported",
            "protected_signer": "unsupported",
        }
        limits = (
            "failure_is_denial",
            "final_input_binding",
            "protected_origin",
            "protected_signer",
            "Cooperative only: Codex hook absence, crash, timeout or malformed output may permit dispatch.",
            "Final input binding is unsupported; later write_stdin is not re-gated.",
            "Protected event origin and protected signer are unsupported; the same-UID host is trusted.",
            "Certificates attest captured hook observations, not independent executor effects or complete output.",
            "Only frozen MCP JSON identity mappings are supported; shell/PTY/stdin/background/child paths deny.",
            "Feedback cap is a wrapper transport bound; native model receipt must be measured separately.",
            "Unsupported reachable paths: " + (", ".join(paths) if paths else "none in measured inventory"),
        )
        return CapabilityReport(
            "codex",
            str(content["profile"]),
            runtime,
            config.sha256,
            predicates,
            False,
            limits,
            (isolation.trace_sha256, str(content["relay_registration_digest"])),
        )
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise _error() from None


def _toml(settings: JsonObject) -> str:
    lines: list[str] = []

    def scalar(value: JsonValue) -> str:
        if type(value) is list:
            return "[" + ", ".join(scalar(item) for item in value) + "]"
        if value is None or isinstance(value, dict):
            raise _error()
        return json.dumps(value, ensure_ascii=False, allow_nan=False)

    def table(value: JsonObject, path: tuple[str, ...]) -> None:
        if path:
            lines.append("[" + ".".join(json.dumps(part) for part in path) + "]")
        for key, item in sorted(value.items()):
            if not isinstance(item, dict):
                lines.append(json.dumps(key) + " = " + scalar(item))
        lines.append("")
        for key, item in sorted(value.items()):
            if isinstance(item, dict):
                table(item, (*path, key))

    table(settings, ())
    return "\n".join(lines)


def _arguments(arguments: tuple[str, ...], native_session_id: str, *, launch: bool = False) -> None:
    # Pinned help establishes these switches. All configuration/provider/worktree
    # overrides and unknown subcommands fail before native activity.
    if not arguments or arguments[0] != "exec":
        raise _error()
    rest = list(arguments[1:])
    allowed = {"--json", "--strict-config", "--skip-git-repo-check", "--dangerously-bypass-hook-trust"}

    def options() -> None:
        while rest and rest[0].startswith("-"):
            if rest.pop(0) not in allowed:
                raise _error()

    options()
    resumed = bool(rest and rest[0] == "resume")
    if resumed:
        rest.pop(0)
        options()
        if len(rest) != 2 or str(UUID(rest[0])) != native_session_id or rest[0] != native_session_id:
            raise _error()
        rest.pop(0)
    if len(rest) != 1 or not rest[0].strip() or rest[0].startswith("-") or (launch and not resumed):
        raise _error("unsupported_native_path")


def codex_configuration(spec: LaunchSpec) -> NativeConfiguration:
    """Generate isolated native config; activation is always explicitly cooperative."""
    try:
        report = codex_capabilities(spec.runtime, spec.config, spec.isolation)
        _binding(spec.binding)
        root, runtime_dir = _scratch(spec.scratch_root), _scratch(spec.runtime_dir)
        if (
            spec.activation is None
            or spec.activation.profile != "native-codex-0.166-cooperative-v1"
            or spec.activation.guarantee_level != "cooperative"
            or spec.binding.session.activation_id != spec.activation.activation_id
            or spec.binding.session.epoch != spec.activation.epoch
            or spec.binding.runtime != spec.runtime
            or spec.binding.profile != spec.activation.profile
            or spec.binding.effective_config_sha256 != spec.config.sha256
            or str(root) != spec.isolation.scratch_root
            or str(runtime_dir) != spec.isolation.runtime_dir
            or spec.gateway_url != spec.config.content["relay_gateway_url"]
            or any(
                report.predicates[key] != "verified"
                for key in (
                    "scratch_path_conformance",
                    "native_id_mapping",
                    "json_schema_inventory",
                    "managed_relay_capture",
                    "synchronous_hook",
                    "strict_broker_reply",
                )
            )
        ):
            raise _error()
        frozen_tools = _decode(tuple[NativeToolBinding, ...], spec.config.content["tool_bindings"])
        if (
            sorted(frozen_tools, key=lambda item: item.provider_name)
            != sorted(spec.binding.tool_bindings, key=lambda item: item.provider_name)
            or not spec.hook_command
        ):
            raise _error()
        if not Path(spec.hook_command[0]).is_absolute() or tuple(spec.hook_command[1:]) != (
            "-m",
            "nemo_relay_nomos.native_codex",
            "--manifest",
            str(root / "native-manifest.json"),
        ):
            raise _error()
        for arg in (*spec.hook_command, *spec.cli_args):
            _text(arg)
        _arguments(spec.cli_args, spec.binding.session.native_session_id)
        native_settings = cast(JsonObject, spec.config.content["native_settings"])
        hooks: JsonObject = {
            "hooks": {
                name: [
                    {
                        "matcher": "*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": shlex.join((*spec.hook_command, mode)),
                                "timeout": spec.config.content["hook_timeout_seconds"],
                                "async": False,
                            }
                        ],
                    }
                ]
                for name, mode in (("PreToolUse", "pre"), ("PostToolUse", "post"))
            }
        }
        manifest: JsonObject = {
            "schema_version": 1,
            "kind": "native-launch",
            "launch_spec": _wire(spec),
            "broker_client_file": {"file": str(root / "broker-native-client.json")},
            "readiness_file": {"file": str(root / "native-readiness.json")},
        }
        files = {
            str(root / "codex-home/config.toml"): _toml(native_settings),
            str(root / "codex-home/hooks.json"): _json(hooks),
            str(root / "native-manifest.json"): _json(manifest, 65536),
        }
        environ = {
            "TMPDIR": str(root / "tmp"),
            "TMP": str(root / "tmp"),
            "TEMP": str(root / "tmp"),
            "XDG_RUNTIME_DIR": str(runtime_dir),
            "XDG_CACHE_HOME": str(root / "cache"),
            "CODEX_HOME": str(root / "codex-home"),
        }
        return NativeConfiguration(
            files, (spec.runtime.executable, *spec.cli_args), environ, spec.config.sha256, report.limits
        )
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise _error("unsupported_runtime_capability") from None


def _protected_parent(path: Path, root: Path | None = None) -> None:
    _scratch(str(path), root)
    parent = path.parent
    while True:
        info = parent.lstat()
        owners = {os.getuid()} if root is not None and parent.is_relative_to(root) else {0, os.getuid()}
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners or info.st_mode & 0o022:
            raise _error()
        if parent == Path("/"):
            break
        parent = parent.parent
    immediate = path.parent.lstat()
    if immediate.st_uid != os.getuid() or stat.S_IMODE(immediate.st_mode) != 0o700:
        raise _error()
    if root is not None:
        info = root.lstat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise _error()


def _file_text(reference: JsonValue, root: Path | None = None) -> str:
    if type(reference) is not dict or set(reference) != {"file"}:
        raise _error()
    path = _scratch(reference["file"], root)
    _protected_parent(path, root)
    # Existing values adapter owns O_NOFOLLOW, regular-file, uid/mode and read bound.
    return resolve({"file": str(path)}, field="native operator file", environ={})


def _versioned(value: JsonObject, kind: str, keys: set[str]) -> None:
    if (
        set(value) != keys | {"schema_version", "kind"}
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 1
        or value["kind"] != kind
    ):
        raise _error()


def _readiness(record: JsonObject, spec: LaunchSpec, now: float) -> None:
    _versioned(
        record,
        "native-readiness",
        {
            "activation_id",
            "epoch",
            "route_id",
            "config_sha256",
            "registration_sha256",
            "binding_evidence_sha256",
            "gateway_canary_sha256",
            "isolation_trace_sha256",
            "checked_at",
            "expires_at",
            "ready",
        },
    )
    for key in ("activation_id", "epoch", "route_id"):
        _text(record[key])
    for key in (
        "config_sha256",
        "registration_sha256",
        "binding_evidence_sha256",
        "gateway_canary_sha256",
        "isolation_trace_sha256",
    ):
        _digest(record[key])
    checked, expires = record["checked_at"], record["expires_at"]
    if (
        type(checked) not in (int, float)
        or type(expires) not in (int, float)
        or not cast(float, checked) <= now < cast(float, expires) <= cast(float, checked) + 60
        or record["ready"] is not True
        or record["activation_id"] != spec.activation.activation_id
        or record["epoch"] != spec.activation.epoch
        or record["config_sha256"] != spec.config.sha256
        or record["registration_sha256"] != spec.config.content["relay_registration_digest"]
        or record["isolation_trace_sha256"] != spec.isolation.trace_sha256
    ):
        raise _error("native_readiness_unavailable")


def _client(record: JsonObject, spec: LaunchSpec, deadline: float = 1.0) -> BrokerClient:
    if (
        set(record) != {"schema_version", "socket_path", "role", "credential"}
        or type(record["schema_version"]) is not int
        or record["schema_version"] != 1
        or record["role"] != "native"
    ):
        raise _error()
    runtime_root = _scratch(spec.runtime_dir)
    socket = _scratch(record["socket_path"], runtime_root)
    _protected_parent(socket, runtime_root)
    info = socket.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise _error()
    credential = _file_text(record["credential"], _scratch(spec.scratch_root)).encode("utf-8", "strict")
    if not credential.strip():
        raise _error()
    client = BrokerClient(str(socket), "native", credential, spec.activation, spec.binding.limits)
    if client.remaining_request_bytes("result.observe", _minimum_report(spec.binding, deadline)) < 0:
        raise _error()
    return client


def _directories(path: Path, root: Path) -> None:
    _scratch(str(path), root)
    _protected_parent(root / "child", root)
    parent = root
    for name in path.relative_to(root).parts:
        parent = parent / name
        if not parent.exists() and not parent.is_symlink():
            parent.mkdir(mode=0o700)
        _protected_parent(parent / "child", root)


def _install(files: dict[str, str], root: Path) -> None:
    for name, content in files.items():
        path = _scratch(name, root)
        _directories(path.parent, root)
        _protected_parent(path, root)
        temporary = path.with_name(".nomos-" + uuid4().hex)
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def codex_main(argv: Sequence[str] | None = None) -> int:
    """Compose only protected operator records, never a store, Council or signer."""
    binding: HookBinding | None = None
    command = "invalid"
    try:
        arguments = list(sys.argv[1:] if argv is None else argv)
        if arguments and arguments[0] in {"configuration", "launch", "pre", "post"}:
            command = arguments[0]
        if arguments.count("--manifest") != 1:
            raise _error()
        position = arguments.index("--manifest")
        if position + 1 >= len(arguments):
            raise _error()
        manifest_path = arguments[position + 1]
        del arguments[position : position + 2]
        if len(arguments) != 1 or arguments[0] not in {"configuration", "launch", "pre", "post"}:
            raise _error()
        command = arguments[0]
        if command != "configuration":
            require_native_host()
        manifest = _load(_file_text({"file": manifest_path}))
        _versioned(manifest, "native-launch", {"launch_spec", "broker_client_file", "readiness_file"})
        spec = _decode(LaunchSpec, manifest["launch_spec"])
        binding = spec.binding
        root = _scratch(spec.scratch_root)
        if _scratch(manifest_path) != root / "native-manifest.json":
            raise _error()
        _protected_parent(root / "native-manifest.json", root)
        config = codex_configuration(spec)
        runtime_root = _scratch(spec.runtime_dir)
        _protected_parent(runtime_root / "child", runtime_root)
        if manifest["broker_client_file"] != {"file": str(root / "broker-native-client.json")} or manifest[
            "readiness_file"
        ] != {"file": str(root / "native-readiness.json")}:
            raise _error()
        if command == "configuration":
            _install(config.files, root)
            sys.stdout.write(
                _json(
                    {
                        "config_sha256": config.config_sha256,
                        "files": list(config.files),
                        "limitations": list(config.limitations),
                    }
                )
            )
            return 0
        readiness = _load(_file_text(manifest["readiness_file"], root))
        _readiness(readiness, spec, time.time())
        deadline = cast(float, readiness["expires_at"])
        client = _client(_load(_file_text(manifest["broker_client_file"], root)), spec, deadline)
        if command in {"pre", "post"}:
            post = command == "post"
            maximum = _MAX_POST_HOOK_INPUT_BYTES if post else binding.limits.rpc_bytes
            raw = sys.stdin.buffer.read(maximum + 1)
            if len(raw) > maximum:
                raise _error()
            # The hook validates the identity envelope and tool response separately.
            event = _parse_object(raw.decode("utf-8", "strict"))
            reply = asyncio.run(
                codex_post(event, binding, client, deadline=deadline)
                if post
                else codex_pre(event, binding, client)
            )
            sys.stdout.write(reply.stdout)
            sys.stderr.write(reply.stderr)
            return reply.exit_code
        _arguments(spec.cli_args, binding.session.native_session_id, launch=True)
        # Every byte inspected by the operator must still match before actual native launch.
        for filename, content in config.files.items():
            expected = content[:-1] if content.endswith("\n") else content
            if _file_text({"file": filename}, root) != expected:
                raise _error()
        if (
            hashlib.sha256(Path(spec.runtime.executable).read_bytes()).hexdigest()
            != spec.runtime.executable_sha256
        ):
            raise _error()
        child_env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
        child_env.update(config.child_environ)
        for key, directory in config.child_environ.items():
            authority = runtime_root if key == "XDG_RUNTIME_DIR" else root
            path = _scratch(directory, authority)
            _directories(path, authority)
        measured = subprocess.run(
            (spec.runtime.executable, "--version"),
            env=child_env,
            cwd=root,
            check=True,
            capture_output=True,
            timeout=10,
        )
        if measured.stdout.decode("utf-8", "strict").strip() != "codex-cli 0.166.0":
            raise _error()
        sys.stderr.write("\n".join(config.limitations) + "\n")
        return subprocess.run(config.argv, env=child_env, cwd=root, check=False).returncode
    except Exception:
        if command in {"pre", "post"}:
            reply = _deny(binding, post=command == "post")
            # A handled prehook refusal must retain successful transport for its deny JSON.
            sys.stdout.write(reply.stdout)
            sys.stderr.write(reply.stderr)
            return reply.exit_code
        sys.stderr.write("Nomos governance unavailable; action denied.")
        return 2


if __name__ == "__main__":
    raise SystemExit(codex_main())
