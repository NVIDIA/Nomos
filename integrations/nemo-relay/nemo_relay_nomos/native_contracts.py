# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Owned native boundary records and ports.

Constructors detach mutable inputs. Structural and authorization validation belongs
at the RPC and core service boundaries; a record alone grants no permission.
Existing storage limits retain their original settings.Limits type identity.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Literal, Protocol, TypeAlias

from .settings import CLAUDE_COUNCIL_SECONDS, CLAUDE_RESPONSE_SECONDS
from .settings import Limits as StoreLimits
from .values import ExcludedToolOffer

JsonValue: TypeAlias = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]
Api: TypeAlias = Literal["openai_chat", "openai_responses", "anthropic_messages"]
Outcome: TypeAlias = Literal["success", "failure", "cancelled", "unknown"]

CLAUDE_PROFILE = "native-claude-2.1.318-cooperative-v1"
# A root-session claim cannot attest execution in an independent child session.
CLAUDE_CHILD_TOOLS = ("Agent", "Task", "Workflow")
CLAUDE_CWD_SCOPE = "claude_tool_input_cwd_v2"
# Per-call tool results only. The automatic signed prompt is separate.
CLAUDE_MAX_CITATIONS = 5
CLAUDE_EVIDENCE_TTL_SECONDS = 10 * 60


def valid_guarded_tool_names(names: object) -> bool:
    """Check an optional exact, case-sensitive Claude tool selection."""
    return names is None or (
        isinstance(names, tuple)
        and bool(names)
        and all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name) for name in names)
        and len(set(names)) == len(names)
    )


def valid_working_directory(value: object) -> bool:
    """Recognize an absolute hook-reported cwd without resolving paths on the broker host."""
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
        return False
    path = PurePosixPath(value)
    return str(path) == value and ".." not in path.parts


__all__ = (
    "RESPONSE_DIAGNOSTICS",
    "CLAUDE_PROFILE",
    "claude_child_session",
    "CLAUDE_CWD_SCOPE",
    "CLAUDE_MAX_CITATIONS",
    "CLAUDE_EVIDENCE_TTL_SECONDS",
    "valid_guarded_tool_names",
    "valid_working_directory",
    "JsonValue",
    "JsonObject",
    "Api",
    "Outcome",
    "StoreLimits",
    "NativeError",
    "NativeLimits",
    "NativeSettings",
    "ExcludedToolOffer",
    "RuntimeManifest",
    "EffectiveConfig",
    "IsolationEvidence",
    "CapabilityReport",
    "ActivationSpec",
    "Activation",
    "SessionBinding",
    "RequestBinding",
    "ToolSchema",
    "RequestHandle",
    "CallKey",
    "NativeKey",
    "CapturedCall",
    "CaptureReceipt",
    "InvocationBinding",
    "ObservedInvocationBinding",
    "ExecutionContext",
    "NativeInvocation",
    "GateDecision",
    "ClaimReceipt",
    "NativeObservation",
    "ObservationReceipt",
    "EvidenceEntry",
    "BrokerConfig",
    "BrokerPort",
    "ModelRequest",
    "AugmentedRequest",
    "ProviderResponse",
    "ProviderFrame",
    "BindingResolver",
    "HookBinding",
    "HookReply",
    "LaunchSpec",
    "NativeConfiguration",
    "ObserverTrust",
    "RelayPolicy",
    "RelayRegistrationPort",
    "RegistrationManifest",
    "NativeToolBinding",
)


@dataclass(frozen=True)
class NativeLimits:
    rpc_bytes: int = 1048576
    schema_bytes: int = 262144
    response_bytes: int = 2097152
    response_seconds: float = 30.0
    calls_per_response: int = 64
    council_bytes: int = 262144
    feedback_bytes: int = 24576
    observation_bytes: int = 262144
    rpc_seconds: float = 15.0
    council_seconds: float = 10.0
    retention_seconds: int = 3600

    @classmethod
    def for_profile(cls, profile: str) -> NativeLimits:
        # The shipped Council configuration allows a two-minute LLM review.
        return (
            cls(response_seconds=CLAUDE_RESPONSE_SECONDS, council_seconds=CLAUDE_COUNCIL_SECONDS)
            if profile == CLAUDE_PROFILE
            else cls()
        )

    def rpc_timeout(self, method: str) -> float:
        if method == "call.authorize" and self.council_seconds > NativeLimits.council_seconds:
            return self.council_seconds + self.rpc_seconds
        return self.rpc_seconds


@dataclass(frozen=True)
class NativeSettings:
    agent_id: str
    council_id: str
    subject: str
    trust: JsonObject
    observer_trust: ObserverTrust
    store_limits: StoreLimits
    profile: str
    acknowledge_cooperative_limits: bool
    supported_tools: tuple[str, ...]
    tool_bindings: tuple[NativeToolBinding, ...]
    limits: NativeLimits
    policy_digest: str
    observer_version: str
    excluded_offers: tuple[ExcludedToolOffer, ...] = ()
    observed_tool_inventory: bool = False
    guarded_tool_names: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "trust", deepcopy(self.trust))
        object.__setattr__(self, "excluded_offers", tuple(self.excluded_offers))


@dataclass(frozen=True)
class RuntimeManifest:
    executable: str
    version: str
    executable_sha256: str
    platform: str


@dataclass(frozen=True)
class EffectiveConfig:
    content: JsonObject
    sha256: str
    tool_inventory: tuple[str, ...]
    unsupported_reachable: tuple[str, ...]

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "content", deepcopy(self.content))


@dataclass(frozen=True)
class IsolationEvidence:
    binary_sha256: str
    config_sha256: str
    scratch_root: str
    runtime_dir: str
    trace_sha256: str
    verified: bool


@dataclass(frozen=True)
class CapabilityReport:
    adapter: str
    profile: str
    runtime: RuntimeManifest
    effective_config_sha256: str
    predicates: dict[str, Literal["verified", "unsupported", "unknown"]]
    supports_enforced: bool
    limits: tuple[str, ...]
    evidence_digests: tuple[str, ...]

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "predicates", deepcopy(self.predicates))


@dataclass(frozen=True)
class ActivationSpec:
    profile: str
    subject: str
    agent_id: str
    council_id: str
    route_id: str
    config_sha256: str
    acknowledge_cooperative_limits: bool


@dataclass(frozen=True)
class Activation:
    activation_id: str
    epoch: str
    profile: str
    guarantee_level: Literal["cooperative"]


@dataclass(frozen=True)
class SessionBinding:
    activation_id: str
    epoch: str
    subject: str
    native_session_id: str
    native_agent_id: str


def claude_child_session(root: SessionBinding, agent_id: object) -> SessionBinding:
    """Derive a cooperative actor scope. Only the broker can admit its first model request."""
    if (
        root.native_agent_id != "root"
        or not isinstance(agent_id, str)
        or agent_id == "root"
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", agent_id)
    ):
        raise NativeError("native_session_mismatch", "not_executed", "Invalid Claude child identity.")
    return replace(root, native_agent_id=agent_id)


@dataclass(frozen=True)
class RequestBinding:
    session: SessionBinding
    request_id: str
    attempt_id: str
    route_id: str


@dataclass(frozen=True)
class ToolSchema:
    tool_name: str
    definition: JsonObject
    guarded: bool

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "definition", deepcopy(self.definition))


@dataclass(frozen=True)
class RequestHandle:
    binding: RequestBinding
    turn_token: str
    schemas_sha256: str
    policy_sha256: str
    context_sha256: str


@dataclass(frozen=True)
class CallKey:
    request: RequestBinding
    provider_response_id: str
    provider_call_id: str


@dataclass(frozen=True)
class NativeKey:
    session: SessionBinding
    native_call_id: str
    invocation_attempt_id: str


@dataclass(frozen=True)
class CapturedCall:
    key: CallKey
    request: RequestHandle
    tool_name: str
    business_arguments: JsonObject
    intent: JsonObject
    source_response_sha256: str
    native_call_alias: str

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "business_arguments", deepcopy(self.business_arguments))
        object.__setattr__(self, "intent", deepcopy(self.intent))


@dataclass(frozen=True)
class CaptureReceipt:
    key: CallKey
    capture_id: str
    committed: bool


@dataclass(frozen=True)
class InvocationBinding:
    call: CallKey
    native: NativeKey | None
    claim_id: str | None


@dataclass(frozen=True)
class ObservedInvocationBinding(InvocationBinding):
    observed_schema_sha256: str
    observed_tool_name: str


@dataclass(frozen=True)
class ExecutionContext:
    cwd: str | None
    shell_argv: tuple[str, ...]
    environment_policy_sha256: str
    pty: bool
    stdin_mode: Literal["none", "initial", "continuation"]
    background: bool
    schema_sha256: str
    policy_sha256: str


@dataclass(frozen=True)
class NativeInvocation:
    call: CallKey
    native: NativeKey
    tool_name: str
    arguments: JsonObject
    context: ExecutionContext

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "arguments", deepcopy(self.arguments))


@dataclass(frozen=True)
class GateDecision:
    status: Literal["denied", "authorized"]
    feedback: JsonObject
    permit_id: str | None
    writ_sha256: str | None
    guarantee_level: Literal["cooperative"]

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "feedback", deepcopy(self.feedback))


@dataclass(frozen=True)
class ClaimReceipt:
    claim_id: str
    call: CallKey
    native: NativeKey
    writ_sha256: str
    boundary: Literal["prehook_claimed"]


@dataclass(frozen=True)
class PersistedArtifactDigest:
    sha256: str
    bytes: int


@dataclass(frozen=True)
class ClaudeCapture:
    cli_preview: bool
    artifact_digest: PersistedArtifactDigest | None


@dataclass(frozen=True)
class NativeObservation:
    call: CallKey
    native: NativeKey
    claim_id: str
    event_id: str
    source: str
    outcome: Outcome
    representation: Literal["hook_json", "hook_text", "hook_preview", "unrepresentable"]
    captured: bytes
    complete: bool
    truncated: bool
    original_bytes: int | None
    finality: Literal["terminal", "launch", "unknown"]
    executed_arguments_sha256: str | None
    claude_capture: ClaudeCapture | None = None


@dataclass(frozen=True)
class ObservationReceipt:
    observation_id: str
    evidence_id: str | None
    evidence_status: Literal["signed_unaccepted", "plugin_certified", "unavailable", "quarantined"]
    captured_sha256: str
    citable: bool


@dataclass(frozen=True)
class EvidenceEntry:
    evidence_id: str
    tool_name: str
    arguments: JsonObject
    outcome: str
    created_at: float

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "arguments", deepcopy(self.arguments))


@dataclass(frozen=True)
class BrokerConfig:
    socket_path: str
    expected_uid: int
    role_credentials: dict[str, bytes] = field(repr=False)
    limits: NativeLimits

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "role_credentials", deepcopy(self.role_credentials))


class BrokerPort(Protocol):
    async def call(self, method: str, payload: JsonObject) -> JsonObject: ...


@dataclass(frozen=True)
class ModelRequest:
    binding: RequestBinding
    api: Api
    body: JsonObject

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "body", deepcopy(self.body))


@dataclass(frozen=True)
class AugmentedRequest:
    request: RequestHandle
    api: Api
    body: JsonObject

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "body", deepcopy(self.body))


@dataclass(frozen=True)
class ProviderResponse:
    api: Api
    body: JsonObject

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "body", deepcopy(self.body))


@dataclass(frozen=True)
class ProviderFrame:
    api: Api
    event: str
    body: JsonObject

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "body", deepcopy(self.body))


class BindingResolver(Protocol):
    async def resolve(self, scope: JsonObject) -> RequestBinding: ...


@dataclass(frozen=True)
class HookBinding:
    tool_bindings: tuple[NativeToolBinding, ...]
    session: SessionBinding
    runtime: RuntimeManifest
    profile: str
    effective_config_sha256: str
    supported_tools: tuple[str, ...]
    limits: NativeLimits
    observed_tool_inventory: bool = False
    guarded_tool_names: tuple[str, ...] | None = None


@dataclass(frozen=True)
class HookReply:
    exit_code: int
    stdout: str
    stderr: str
    decision: Literal["deny", "allow", "observed"]

    @classmethod
    def from_observation(
        cls,
        receipt: ObservationReceipt,
        captured: bytes,
        *,
        event: Literal["PostToolUse", "PostToolUseFailure"],
        terminal: bool,
        feedback_bytes: int,
        report_unavailable: bool = False,
    ) -> HookReply:
        """Disclose only verified IDs. A missing certificate says nothing about tool success."""
        if receipt.captured_sha256 != hashlib.sha256(captured).hexdigest():
            raise ValueError("Observation digest mismatch")
        if receipt.citable:
            evidence_id = receipt.evidence_id
            if (
                not terminal
                or receipt.evidence_status != "plugin_certified"
                or evidence_id is None
                or re.fullmatch(r"ev_[0-9a-f]{32}", evidence_id) is None
            ):
                raise ValueError("Invalid citable observation receipt")
            output = json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": event,
                        "additionalContext": "Nomos tool observation receipt: " + evidence_id,
                    }
                },
                separators=(",", ":"),
            )
            if len(output) <= feedback_bytes:  # The fixed message and validated ID are ASCII.
                return cls(0, output, "", "observed")
        elif report_unavailable and terminal and receipt.evidence_status == "unavailable":
            output = json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": event,
                        "additionalContext": "Nomos observed this tool result but has no citable receipt. Do not repeat the action to obtain one.",
                    }
                },
                separators=(",", ":"),
            )
            if len(output) <= feedback_bytes:
                return cls(0, output, "", "observed")
        return cls(0, "{}", "", "observed")


@dataclass(frozen=True)
class LaunchSpec:
    runtime: RuntimeManifest
    config: EffectiveConfig
    isolation: IsolationEvidence
    activation: Activation
    binding: HookBinding
    scratch_root: str
    runtime_dir: str
    gateway_url: str
    hook_command: tuple[str, ...]
    cli_args: tuple[str, ...]

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "config", deepcopy(self.config))


@dataclass(frozen=True)
class NativeConfiguration:
    files: dict[str, str]
    argv: tuple[str, ...]
    child_environ: dict[str, str]
    config_sha256: str
    limitations: tuple[str, ...]

    def __post_init__(self) -> None:
        """Detach caller-owned data before crossing a native boundary."""
        object.__setattr__(self, "files", deepcopy(self.files))
        object.__setattr__(self, "child_environ", deepcopy(self.child_environ))


@dataclass(frozen=True)
class ObserverTrust:
    executor_id: str
    public_key_hex: str
    council_id: str
    agent_id: str
    status: Literal["unverified", "registered_enabled", "disabled", "revoked"]
    valid_until: float
    policy_version: str
    acceptance_evidence_sha256: str | None


@dataclass(frozen=True)
class RelayPolicy:
    guarded_tools: tuple[str, ...]
    control_tools: tuple[str, ...]
    supported_tools: tuple[str, ...]
    evidence_enabled: bool
    allowed_apis: tuple[Api, ...]
    excluded_offers: tuple[ExcludedToolOffer, ...] = ()
    observed_tool_inventory: bool = False
    guarded_tool_names: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "excluded_offers", tuple(self.excluded_offers))


class RelayRegistrationPort(Protocol):
    def register_llm_request_intercept(
        self, name: str, callback: Callable[..., object], *, priority: int = 0, break_chain: bool = False
    ) -> None: ...

    def register_llm_execution_intercept(
        self, name: str, callback: Callable[..., object], *, priority: int = 0
    ) -> None: ...

    def register_llm_stream_execution_intercept(
        self, name: str, callback: Callable[..., object], *, priority: int = 0
    ) -> None: ...


@dataclass(frozen=True)
class RegistrationManifest:
    names: tuple[str, ...]
    surfaces: tuple[str, ...]
    sdk_version: str
    capture_registered: bool


@dataclass(frozen=True)
class NativeToolBinding:
    provider_name: str
    native_name: str
    schema_sha256: str
    argument_projection: Literal["identity"]
    context: ExecutionContext

    def for_observed_schema(self, name: str, digest: str) -> NativeToolBinding:
        """Bind a local Claude tool to this request's exact offer and launch environment."""
        return NativeToolBinding(name, name, digest, "identity", replace(self.context, schema_sha256=digest))


RESPONSE_DIAGNOSTICS = (
    "edit_replace_all_missing",
    "evidence_not_offered",
    "evidence_duplicate",
    "broker_protocol_error",
    "duplicate_argument_key",
    "duplicate_tool_schema",
    "excluded_offer_mismatch",
    "intent_missing",
    "intent_schema_collision",
    "intent_turn_mismatch",
    "invalid_content_block_type",
    "invalid_content_delta_type",
    "invalid_json",
    "invalid_native_intent",
    "invalid_relay_policy",
    "invalid_tool_arguments",
    "json_complexity_exceeded",
    "missing_provider_identity",
    "missing_tool_arguments",
    "native_binding_unavailable",
    "native_capture_failed",
    "native_execution_failed",
    "native_registration_conflict",
    "native_registration_unavailable",
    "native_request_capacity",
    "native_request_failed",
    "native_route_closed",
    "native_stream_close_failed",
    "provider_arguments_conflict",
    "provider_event_conflict",
    "provider_identity_conflict",
    "provider_incomplete",
    "request_conflict",
    "request_expired",
    "response_call_limit",
    "response_deadline_exceeded",
    "response_size_exceeded",
    "schema_size_exceeded",
    "tool_arguments_not_object",
    "tool_arguments_too_large",
    "unexpected_native_intent",
    "unsupported_native_path",
    "unsupported_provider_api",
    "unsupported_provider_event",
    "unsupported_provider_response",
    "unsupported_request_shape",
    "unsupported_stop_reason",
    "unsupported_tool_choice",
    "unsupported_tool_schema",
    "user_context_size_exceeded",
)


class NativeError(ValueError):
    """Safe public refusal diagnostic; never includes caught exception details."""

    def __init__(self, code: str, execution_status: Literal["not_executed", "unknown"], message: str) -> None:
        super().__init__(message)
        self.code = code
        self.execution_status = execution_status
        self.message = message
        self.diagnostic = code if code in RESPONSE_DIAGNOSTICS else "native_capture_failed"


class BrokerRefusal(NativeError):
    """Application refusal from the broker's validated reply to this exact RPC."""
