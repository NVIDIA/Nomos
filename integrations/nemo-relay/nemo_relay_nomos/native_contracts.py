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
from dataclasses import dataclass, field
from typing import Literal, Protocol, TypeAlias

from .settings import Limits as StoreLimits
from .values import ExcludedToolOffer

JsonValue: TypeAlias = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]
Api: TypeAlias = Literal["openai_chat", "openai_responses", "anthropic_messages"]
Outcome: TypeAlias = Literal["success", "failure", "cancelled", "unknown"]

__all__ = (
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
    ) -> HookReply:
        """Expose only a verified, citable terminal receipt to the next model turn."""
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


class NativeError(ValueError):
    """Safe public refusal diagnostic; never includes caught exception details."""

    def __init__(self, code: str, execution_status: Literal["not_executed", "unknown"], message: str) -> None:
        super().__init__(message)
        self.code = code
        self.execution_status = execution_status
        self.message = message
