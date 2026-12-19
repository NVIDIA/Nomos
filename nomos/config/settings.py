# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Configuration settings for Nomos.

Pydantic-based settings for LLM backends, council members,
and the overall council deployment.
"""

import copy
import logging
import math
import os
import ssl
import sys
import unicodedata
from collections.abc import Mapping
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import (
    AliasChoices,
    BaseModel,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from nomos.config.strict_yaml import strict_safe_load
from nomos.level_0.tool_catalog import resolve_tool_review_context
from nomos.level_0.types.tool_definition import TrustedToolDefinition
from nomos_runtime import (
    BindCheck,
    ClientTLSConfig,
    SecretCheck,
    TLSConfigurationError,
    require_secure_url,
    strict_transport_profile,
    validate_deployment_preflight,
)

logger = logging.getLogger(__name__)


class ScreeningConfigurationError(ValueError):
    """An enabled Council cannot apply its configured screening policy."""


# Security-relevant keys that earlier revisions accepted but never enforced. They
# have been removed from the models, so Pydantic's default extra="ignore" would
# now drop them in silence — the same false sense of security the executor guards
# against in executors/docker/config.py::_validate_unimplemented_fields. These are
# rejected by name rather than with extra="forbid", so unrelated keys still load.
_UNENFORCED_MEMBER_KEYS = {
    "require_mfa": "human multi-factor approval is not implemented",
    "require_cryptographic_auth": "per-member signature checks are not implemented",
    "allowed_environments": "per-member environment scoping is not implemented",
    "max_risk_level": "per-member risk ceilings are not implemented",
    "auto_approve_patterns": "per-member auto-approval is not implemented",
    "cooldown_seconds": "per-member cooldowns are not implemented",
}
_UNENFORCED_COUNCIL_KEYS = {
    "audit": "the audit block (including webhook_url) was never read",
    "agent_auth": "the agent_auth block (including allowed_agent_ips) was never read",
}


def _reject_unenforced_keys(data: Any, known: dict[str, str], where: str) -> Any:
    """Fail fast when config sets a security control the runtime does not enforce."""
    if not isinstance(data, dict):
        return data
    found = [f"  - {where}.{key}: {why}" for key, why in known.items() if key in data]
    if found:
        rendered = "\n".join(found)
        raise ValueError(
            "The following council config fields are not enforced by this runtime.\n"
            "To prevent a false sense of security, startup is blocked when they are set:\n"
            f"{rendered}\n"
            "Remove them, or use a control the runtime actually applies "
            "(permission scopes, OPA policy, chairman risk levels, executor profiles)."
        )
    return data


def _resolve_env_reference(value: Any, default: Any = "") -> Any:
    """Resolve simple ${VAR} or ${VAR:-default} references used in YAML config."""
    if not isinstance(value, str):
        return value
    if not (value.startswith("${") and value.endswith("}")):
        return value

    expression = value[2:-1]
    if ":-" in expression:
        env_var, fallback = expression.split(":-", 1)
    else:
        env_var, fallback = expression, default
    resolved = os.environ.get(env_var)
    return fallback if resolved in (None, "") else resolved


class LLMProvider(StrEnum):
    """Supported LLM providers."""

    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    NIM = "nim"
    NV_INFERENCE = "nv_inference"


class LLMBackendConfig(BaseModel):
    """Configuration for a single LLM backend."""

    provider: LLMProvider
    model: str
    api_key: str = Field(
        default="", description="API key (use env var reference like ${OPENAI_API_KEY})"
    )
    base_url: str = Field(default="", description="Custom API base URL")
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1)
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = Field(
        default=None,
        description="Optional NVIDIA Inference Hub reasoning effort. Omit for provider defaults.",
    )
    max_concurrent: int = Field(
        default=4,
        ge=1,
        description=(
            "Maximum in-flight requests to the endpoint this backend talks to. "
            "Shared across all backends and councils targeting the same "
            "(provider, base_url); size to provider_limit / council_replicas"
        ),
    )
    request_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="Per-request timeout passed to the provider SDK client",
    )
    sdk_max_retries: int = Field(
        default=0,
        ge=0,
        description=(
            "Retries performed inside the provider SDK client. Default 0 so the "
            "council's own retry loop is the single retry authority"
        ),
    )
    overload_latency_threshold_seconds: float = Field(
        default=120.0,
        ge=0,
        description=(
            "Fast-fail new council work when a new request's projected response "
            "time (queue drain + one call, from the endpoint limiter's latency "
            "EWMA) exceeds this many seconds. Queue depth never matters by "
            "itself. 0 disables shedding"
        ),
    )

    @model_validator(mode="after")
    def validate_reasoning_provider(self) -> "LLMBackendConfig":
        if self.reasoning_effort is not None and self.provider != LLMProvider.NV_INFERENCE:
            raise ValueError("reasoning_effort requires the nv_inference provider")
        return self

    @field_validator("api_key", mode="before")
    @classmethod
    def resolve_env_var(cls, v: str) -> str:
        """Resolve environment variable references like ${VAR_NAME}."""
        if v.startswith("${") and v.endswith("}"):
            env_var = v[2:-1]
            resolved = os.environ.get(env_var, "")
            if not resolved:
                raise ValueError(f"Environment variable {env_var} not set")
            return resolved
        return v


class CouncilMemberConfig(BaseModel):
    """
    Configuration for a single council member agent.

    Each member has an LLM backend and a set of priorities that
    shape how they evaluate intents. The system prompt is built
    from these priorities.
    """

    @model_validator(mode="before")
    @classmethod
    def reject_unenforced_member_controls(cls, data: Any) -> Any:
        return _reject_unenforced_keys(data, _UNENFORCED_MEMBER_KEYS, "members[]")

    id: str = Field(..., min_length=1, description="Unique member identifier")
    backend: str = Field(..., description="Name of the LLM backend to use (key in llm_backends)")
    weight: int = Field(default=1, ge=1, description="Voting weight")
    display_name: str = Field(default="", description="Human-readable name")

    priorities: list[str] = Field(
        default_factory=list,
        min_length=1,
        description="Ordered list of evaluation priorities",
    )
    system_prompt_override: str = Field(
        default="",
        description="Optional full system prompt override (bypasses priority-based generation)",
    )
    evaluation_criteria: dict[str, str] = Field(
        default_factory=dict,
        description="Named criteria with descriptions for structured evaluation",
    )

    def build_system_prompt(self, *, allow_human_approval: bool = False) -> str:
        """
        Build the system prompt from priorities and criteria.

        Returns
        -------
        str
            The complete system prompt for the council member.
        """
        if self.system_prompt_override:
            return self.system_prompt_override

        decision_rules = ['- "decision" must be exactly "approve" or "deny".']
        if allow_human_approval:
            decision_rules = [
                'For this tool call, "decision" must be exactly "approve", '
                '"requires_human_approval", or "deny".',
                'Use "requires_human_approval" only when human consent would resolve '
                'your remaining concern. Use "deny" if the operation should remain blocked '
                "even with human consent. Explain what the person would need to approve.",
            ]

        prompt_parts = [
            "You are a council member reviewing privileged action"
            " requests in a multi-agent system.",
            (
                "Your role is to evaluate whether a proposed tool call should proceed."
                if allow_human_approval
                else "Your role is to evaluate whether an intent"
                " (a proposed action) should be APPROVED or DENIED."
            ),
            "",
            "You will receive the full intent including the exact command, target environment,",
            "context, justification, and blast radius. Evaluate it carefully.",
            "",
            "Evidence has trust levels. Certified executor evidence has already been",
            "validated by the council service against a registered trusted executor",
            "public key: the signature, executor key fingerprint, signed command/result",
            "payload, and stdout/stderr hashes matched. Treat that as verified output",
            "from the named trusted executor, under the deployment assumption that the",
            "executor private key is secure. Plain evidence, description, justification,",
            "context, ticket numbers, and blast-radius prose are agent-asserted claims;",
            "use them as context, but do not confuse them with certified evidence.",
            "",
            "If the intent includes Packaged Files, those files are first-class",
            "request artifacts, not missing prose. Their bytes, path, mode, and",
            "SHA-256 digest are carried in the structured intent and, if approved,",
            "are bound into the signed writ. The Code Review council member receives",
            "the decoded file contents before you vote. Use the Code Review Analysis",
            "as the file-content evidence; do not require the requester to paste the",
            "full file contents into the description, justification, or context solely",
            "because a packaged-file workflow is used. Deny if Code Review is absent,",
            "denies, is inconclusive, or if the reviewed behavior still conflicts with",
            "the command, scope, blast radius, rollback, or your own priorities.",
            "",
        ]

        if self.priorities:
            prompt_parts.append("YOUR PRIORITIES (in order of importance):")
            for i, priority in enumerate(self.priorities, 1):
                prompt_parts.append(f"  {i}. {priority}")
            prompt_parts.append("")

        if self.evaluation_criteria:
            prompt_parts.append("EVALUATION CRITERIA:")
            for name, desc in self.evaluation_criteria.items():
                prompt_parts.append(f"  - {name}: {desc}")
            prompt_parts.append("")

        prompt_parts.extend(
            [
                "RESPONSE FORMAT:",
                "Respond with a single JSON object and nothing else.",
                "{",
                '  "decision": "approve",',
                '  "reasoning": "REQUIRED — at least two full sentences stating'
                " the specific evidence from the intent that drove your decision."
                " Never empty. Never the string 'null'. Never 'see above'.\",",
                '  "risk_concerns": ["list of specific concerns if any"],',
                '  "conditions": ["conditions that must be met for approval, if any"],',
                '  "guidance": "if denying, explain how the request'
                ' could be narrowed or improved to gain approval"',
                "}",
                "",
                "REASONING IS MANDATORY. A response with an empty, missing, null,",
                "or whitespace-only reasoning field is a protocol violation and",
                (
                    "will be rejected. Every decision must cite"
                    if allow_human_approval
                    else "will be rejected. Every decision — approve OR deny — must cite"
                ),
                "concrete evidence from the intent fields (description,",
                "justification, command, target, blast radius, rollback plan,",
                "and clearly labeled agent-asserted or certified evidence).",
                "",
                "Allowed values:",
                *decision_rules,
                "",
                "Be rigorous and security-conscious, but do not deny solely because",
                "a request uses a powerful tool or because incidental business metadata",
                "cannot be independently verified. Approve well-scoped operational work",
                "when the command, scope, and rollback evidence are sufficient.",
                "If you deny, provide actionable guidance on how the request could be",
                "narrowed or evidenced to become acceptable.",
            ]
        )

        return "\n".join(prompt_parts)


class MCPServerConfig(BaseModel):
    """Configuration for the Nomos MCP server."""

    host: str = Field(default="localhost", description="MCP server host")
    port: int = Field(default=9901, ge=1, le=65535, description="MCP server port")
    transport: str = Field(default="streamable-http", description="MCP transport type")
    server_name: str = Field(default="Nomos Council", description="MCP server name")
    enable_debate: bool = Field(
        default=False,
        description="Enable debate rounds when council vote is not unanimous",
    )
    max_debate_rounds: int = Field(
        default=1,
        ge=1,
        le=25,
        description="Maximum number of debate rounds (1-25)",
    )
    max_concurrency: int | None = Field(
        default=None,
        ge=0,
        description="Optional per-tool concurrency cap override (0 = uncapped)",
    )
    max_request_bytes: int = Field(
        default=16 * 1024 * 1024,
        ge=1,
        description="Maximum HTTP request body size in bytes",
    )
    body_read_timeout_seconds: float = Field(
        default=30.0,
        gt=0.0,
        description="Timeout in seconds for reading an HTTP request body",
    )
    allowed_hosts: list[str] = Field(
        default_factory=list,
        description="Explicit allowed HTTP Host header values",
    )
    allowed_origins: list[str] = Field(
        default_factory=list,
        description="Explicit allowed HTTP Origin header values",
    )
    allow_unauthenticated_management_read: bool | None = Field(
        default=None,
        description=(
            "Allow unauthenticated council_list_councils and council_show_council calls "
            "(None falls back to COUNCIL_MANAGEMENT_ALLOW_UNAUTHENTICATED_READ, default true)"
        ),
    )

    @field_validator("host", "transport", "server_name", mode="before")
    @classmethod
    def resolve_string_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, "")

    @field_validator("port", mode="before")
    @classmethod
    def resolve_port_env_var(cls, value: Any) -> Any:
        return _resolve_env_reference(value, 9901)


NATConfig = MCPServerConfig


class RedisConfig(BaseModel):
    """Configuration for Redis connection."""

    mode: str = Field(
        default="${COUNCIL_REDIS_MODE:-standalone}",
        validate_default=True,
        description="Redis topology: standalone or sentinel",
    )
    host: str = Field(
        default="${COUNCIL_REDIS_HOST:-localhost}",
        validate_default=True,
        description="Redis host",
    )
    port: int = Field(default=6379, ge=1, le=65535, description="Redis port")
    db: int = Field(default=0, ge=0, description="Redis database number")
    password: str = Field(
        default="${COUNCIL_REDIS_PASSWORD:-}",
        validate_default=True,
        description="Redis password (use ${ENV_VAR} syntax)",
    )
    tls: bool = Field(
        default="${COUNCIL_REDIS_TLS_ENABLED:-false}",
        validate_default=True,
        description="Use verified TLS for Redis and Sentinel connections",
    )
    tls_ca_file: str = Field(
        default="${COUNCIL_REDIS_TLS_CA_FILE:-}",
        validate_default=True,
        description="CA bundle used to verify Redis and Sentinel servers",
    )
    tls_cert_file: str = Field(
        default="${COUNCIL_REDIS_TLS_CERT_FILE:-}",
        validate_default=True,
        description="Client certificate presented to Redis and Sentinel",
    )
    tls_key_file: str = Field(
        default="${COUNCIL_REDIS_TLS_KEY_FILE:-}",
        validate_default=True,
        description="Private key for the Redis client certificate",
    )
    tls_verify_hostname: bool = Field(
        default="${COUNCIL_REDIS_TLS_VERIFY_HOSTNAME:-true}",
        validate_default=True,
        description="Verify Redis/Sentinel hostnames against certificate SANs",
    )
    tls_minimum_version: str = Field(
        default="${COUNCIL_REDIS_TLS_MINIMUM_VERSION:-TLSv1.2}",
        validate_default=True,
        description="Minimum TLS version for Redis and Sentinel connections",
    )
    key_prefix: str = Field(default="nomos:", description="Namespace prefix for all Redis keys")
    sentinel_service_name: str = Field(
        default="${COUNCIL_REDIS_SENTINEL_SERVICE_NAME:-}",
        validate_default=True,
        description="Redis Sentinel master name",
    )
    sentinel_nodes: list[str] = Field(
        default="${COUNCIL_REDIS_SENTINEL_NODES:-}",
        validate_default=True,
        description="Sentinel host:port nodes",
    )
    sentinel_password: str = Field(
        default="${COUNCIL_REDIS_SENTINEL_PASSWORD:-}",
        validate_default=True,
        description="Optional Sentinel auth password",
    )
    connect_timeout_ms: int = Field(default=1000, ge=1, description="Redis connect timeout")
    command_timeout_ms: int = Field(default=1000, ge=1, description="Redis command timeout")
    account_integrity_key: str = Field(
        default="${COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY:-}",
        validate_default=True,
        description="Optional HMAC key for Redis account-critical state",
    )

    @field_validator(
        "mode",
        "host",
        "password",
        "sentinel_service_name",
        "sentinel_password",
        "account_integrity_key",
        "tls_ca_file",
        "tls_cert_file",
        "tls_key_file",
        "tls_minimum_version",
        mode="before",
    )
    @classmethod
    def resolve_env_vars(cls, value: Any, info) -> str:
        """Resolve environment variable references like ${VAR}."""
        default = "localhost" if info.field_name == "host" else ""
        resolved = _resolve_env_reference(value, default)
        if not resolved and info.field_name == "host":
            return "localhost"
        return cast(str, resolved)

    @field_validator("port", "db", "connect_timeout_ms", "command_timeout_ms", mode="before")
    @classmethod
    def resolve_int_env_vars(cls, v: Any, info) -> Any:
        defaults = {
            "port": 6379,
            "db": 0,
            "connect_timeout_ms": 1000,
            "command_timeout_ms": 1000,
        }
        return _resolve_env_reference(v, defaults[info.field_name])

    @field_validator("tls", "tls_verify_hostname", mode="before")
    @classmethod
    def resolve_bool_env_vars(cls, v: Any, info) -> Any:
        return _resolve_env_reference(v, info.field_name == "tls_verify_hostname")

    @field_validator("sentinel_nodes", mode="before")
    @classmethod
    def resolve_sentinel_nodes(cls, v: Any) -> Any:
        resolved = _resolve_env_reference(v, "")
        if isinstance(resolved, str):
            return [item.strip() for item in resolved.split(",") if item.strip()]
        return resolved

    @field_validator("mode")
    @classmethod
    def normalize_mode(cls, value: str) -> str:
        mode = value.strip().lower()
        if mode not in {"standalone", "sentinel"}:
            raise ValueError("redis.mode must be 'standalone' or 'sentinel'")
        return mode

    @model_validator(mode="after")
    def validate_topology(self) -> "RedisConfig":
        if self.tls:
            if not self.tls_ca_file:
                raise ValueError("redis.tls_ca_file is required when redis.tls=true")
            if bool(self.tls_cert_file) != bool(self.tls_key_file):
                raise ValueError("redis TLS certificate and key must be configured together")
        elif any((self.tls_ca_file, self.tls_cert_file, self.tls_key_file)):
            raise ValueError("redis TLS material configured while redis.tls=false")
        if self.mode == "sentinel":
            if not self.sentinel_service_name:
                raise ValueError("redis.sentinel_service_name is required in sentinel mode")
            if not self.sentinel_nodes:
                raise ValueError("redis.sentinel_nodes is required in sentinel mode")
        return self


class StorageConfig(BaseModel):
    """Durable storage backend selection.

    mode "redis" (default) keeps the status quo: Redis holds both durable and
    ephemeral state. mode "postgres" makes PostgreSQL the durable source of
    truth (accounts, writs, intents, ledger) while Redis keeps only nonces,
    rate counters, and cache — the shape required for multi-replica HA.
    """

    mode: str = Field(
        default="${COUNCIL_STORAGE_MODE:-redis}",
        validate_default=True,
        description="Durable storage backend: redis or postgres",
    )
    host_approval_claims: Literal["disabled", "enabled"] = Field(
        default="disabled",
        description=(
            "Enable PostgreSQL approval claims before issuing host-approved Writs. "
            "Claims use synchronous_commit=on; the database deployment must preserve "
            "acknowledged commits across recovery and any failover."
        ),
    )
    dsn: str = Field(
        default="${COUNCIL_DATABASE_URL:-}",
        validate_default=True,
        description="PostgreSQL connection DSN",
    )
    pool_min_size: int = Field(default=1, ge=0, description="Async store pool minimum")
    pool_max_size: int = Field(default=10, ge=1, description="Async store pool maximum")
    ledger_pool_min_size: int = Field(default=1, ge=0, description="Ledger sync pool minimum")
    ledger_pool_max_size: int = Field(default=4, ge=1, description="Ledger sync pool maximum")
    connect_timeout_s: float = Field(default=5.0, gt=0, description="Connection timeout")
    statement_timeout_ms: int = Field(
        default=5000, ge=1, description="Per-statement timeout inside ledger transactions"
    )
    lock_timeout_ms: int = Field(
        default=2000, ge=1, description="Row/advisory lock acquisition timeout"
    )
    append_max_retries: int = Field(
        default=5, ge=0, description="Ledger append retry attempts before failing closed"
    )
    run_migrations_on_startup: bool = Field(
        default=True, description="Apply pending schema migrations at service startup"
    )

    @field_validator("mode", "dsn", mode="before")
    @classmethod
    def resolve_env_vars(cls, value: Any) -> str:
        return cast(str, _resolve_env_reference(value, ""))

    @field_validator("mode")
    @classmethod
    def normalize_mode(cls, value: str) -> str:
        mode = value.strip().lower() or "redis"
        if mode not in {"redis", "postgres"}:
            raise ValueError("storage.mode must be 'redis' or 'postgres'")
        return mode

    @model_validator(mode="after")
    def validate_postgres_requirements(self) -> "StorageConfig":
        if self.host_approval_claims != "disabled" and self.mode != "postgres":
            raise ValueError(
                "storage.host_approval_claims=enabled requires storage.mode=postgres; "
                f"received {self.mode}"
            )
        if self.mode == "postgres" and not self.dsn:
            raise ValueError(
                "storage.dsn (or COUNCIL_DATABASE_URL) is required when storage.mode=postgres"
            )
        if self.mode == "postgres":
            from nomos_runtime import require_strict_postgres, strict_transport_profile

            require_strict_postgres(
                self.dsn, strict=strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE"))
            )
        return self


class SigningConfig(BaseModel):
    """Signer provider selection.

    provider "local" (default) keeps Ed25519 keys on disk/in memory via the
    existing CouncilKeyManager paths. provider "vault" signs through the Vault
    transit engine so private key bytes never reach the pod filesystem.
    Env names match the deployment contract (app-contract-v1).
    """

    provider: str = Field(
        default="${NOMOS_SIGNER_PROVIDER:-local}",
        validate_default=True,
        description="Signer backend: local or vault",
    )
    council_key_id: str = Field(
        default="${COUNCIL_SIGNER_KEY_ID:-}",
        validate_default=True,
        description="Vault transit key name used for council writ/ledger signing",
    )
    vault_addr: str = Field(
        default="${NOMOS_VAULT_ADDR:-}",
        validate_default=True,
        description="Vault server address (https://...)",
    )
    vault_namespace: str = Field(
        default="${NOMOS_VAULT_NAMESPACE:-}",
        validate_default=True,
        description="Optional Vault enterprise namespace",
    )
    vault_transit_mount: str = Field(
        default="${NOMOS_VAULT_TRANSIT_MOUNT:-transit}",
        validate_default=True,
        description="Mount path of the transit secrets engine",
    )
    vault_k8s_role: str = Field(
        default="${NOMOS_VAULT_K8S_ROLE:-}",
        validate_default=True,
        description="Vault kubernetes-auth role (preferred auth when set)",
    )
    vault_k8s_token_path: str = Field(
        default="${NOMOS_VAULT_K8S_TOKEN_PATH:-/var/run/secrets/nomos/vault-token}",
        validate_default=True,
        description="Projected service-account JWT path for kubernetes auth",
    )
    vault_role_id: str = Field(
        default="${VAULT_ROLE_ID:-}",
        validate_default=True,
        description="AppRole role_id fallback auth",
    )
    vault_secret_id: str = Field(
        default="${VAULT_SECRET_ID:-}",
        validate_default=True,
        description="AppRole secret_id fallback auth",
    )
    timeout_s: float = Field(
        default=5.0,
        gt=0,
        description=(
            "Vault HTTP timeout for one socket operation; one request and its "
            "response together are allowed twice this"
        ),
    )
    writ_workers: int = Field(
        default=4,
        ge=1,
        le=128,
        description="Experimental maximum concurrent writ signing workers per service",
    )
    writ_capacity: int = Field(
        default=64,
        ge=1,
        le=10000,
        description="Maximum active plus waiting writ signatures per service",
    )

    @field_validator(
        "provider",
        "council_key_id",
        "vault_addr",
        "vault_namespace",
        "vault_transit_mount",
        "vault_k8s_role",
        "vault_k8s_token_path",
        "vault_role_id",
        "vault_secret_id",
        mode="before",
    )
    @classmethod
    def resolve_env_vars(cls, value: Any, info) -> str:
        defaults = {
            "provider": "local",
            "vault_transit_mount": "transit",
            "vault_k8s_token_path": "/var/run/secrets/nomos/vault-token",
        }
        return cast(str, _resolve_env_reference(value, defaults.get(info.field_name, "")))

    @field_validator("provider")
    @classmethod
    def normalize_provider(cls, value: str) -> str:
        provider = value.strip().lower() or "local"
        if provider not in {"local", "vault"}:
            raise ValueError("signing.provider must be 'local' or 'vault'")
        return provider

    @model_validator(mode="after")
    def validate_vault_requirements(self) -> "SigningConfig":
        if self.provider == "vault":
            if not self.vault_addr:
                raise ValueError("signing.vault_addr (NOMOS_VAULT_ADDR) is required for vault")
            if not self.council_key_id:
                raise ValueError(
                    "signing.council_key_id (COUNCIL_SIGNER_KEY_ID) is required for vault"
                )
        return self


class SystemOneChairmanConfig(BaseModel):
    """Quorum gates for ``chairman.provider: system_one``.

    The connection itself is the ``system_one`` block.
    """

    min_risk_confidence: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "A 'low' or 'medium' risk_level below this confidence is reported as 'high': "
            "an unsure answer must not lengthen the writ TTL"
        ),
    )
    quorum_min_confidence: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description="Minimum confidence in a 'low' risk_level before quorum may be chosen",
    )
    quorum_min_read_only: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description="Minimum P(read-only) from the triage gate before quorum may be chosen",
    )


class ChairmanConfig(BaseModel):
    """
    Configuration for the council chairman.

    The chairman does not vote. They assess risk and decide the approval
    threshold. Unanimous approval is the default; quorum is honored only
    when allow_quorum is explicitly enabled.
    """

    enabled: bool = Field(default=False, description="Whether to use a chairman")
    provider: str = Field(
        default="llm",
        description=(
            "'llm' (chat model via backend) or 'system_one' (derived from the member-zero "
            "system one vector; requires system_one.enabled)"
        ),
    )
    system_one: SystemOneChairmanConfig = Field(
        default_factory=SystemOneChairmanConfig,
        description="Quorum gates used when provider is 'system_one'",
    )
    backend: str = Field(default="", description="Name of the LLM backend to use")
    system_prompt_override: str = Field(
        default="", description="Override the default chairman system prompt"
    )
    allow_quorum: bool = Field(
        default=False,
        description=(
            "Allow the chairman to choose quorum. Defaults false so unanimous is the "
            "baseline unless quorum is explicitly enabled in deployment config."
        ),
    )
    parallel_member_evaluation: bool = Field(
        default=True,
        description=(
            "Evaluate the chairman and initial voting members concurrently. Set false to "
            "restore the legacy chairman-then-submit-then-members ordering."
        ),
    )

    @field_validator("provider")
    @classmethod
    def validate_provider(cls, value: str) -> str:
        if value not in ("llm", "system_one"):
            raise ValueError("chairman.provider must be 'llm' or 'system_one'")
        return value

    @model_validator(mode="after")
    def validate_quorum_requires_chairman(self) -> "ChairmanConfig":
        if self.allow_quorum and not self.enabled:
            raise ValueError(
                "chairman.allow_quorum=true requires chairman.enabled=true. "
                "Set chairman.enabled=true to enable quorum, or set "
                "chairman.allow_quorum=false to keep the chairman disabled."
            )
        return self


class CodeReviewConfig(BaseModel):
    """Configuration for packaged-file code review."""

    enabled: bool = Field(default=False, description="Review packaged files before council voting")
    backend: str = Field(default="", description="Name of the LLM backend to use")
    display_name: str = Field(default="Code Review", description="Human-readable reviewer name")
    max_file_bytes: int = Field(
        default=131072,
        ge=1024,
        le=1048576,
        description="Maximum bytes per packaged file included in code review prompts",
    )
    system_prompt_override: str = Field(
        default="", description="Override the default code review system prompt"
    )


class OPAConfig(BaseModel):
    """Configuration for Open Policy Agent intent filtering."""

    @model_validator(mode="before")
    @classmethod
    def reject_obsolete_shell_binding_name(cls, data: Any) -> Any:
        """Reject the draft field name rather than silently disabling shell analysis."""
        if isinstance(data, Mapping) and "shell_tool_arguments" in data:
            raise ValueError(
                "opa.shell_tool_arguments was renamed to opa.shell_command_arguments; "
                "update the configuration key"
            )
        return data

    enabled: bool = Field(default=True, description="Evaluate intents with OPA before council")
    url: str = Field(default="http://localhost:8181", description="OPA base URL")
    decision_path: str = Field(
        default="/v1/data/nomos/intent/decision",
        description="OPA Data API path or package-relative decision path",
    )
    timeout_ms: int = Field(default=500, ge=1, le=60000, description="OPA HTTP phase timeout")
    max_connections: int = Field(default=32, ge=1, le=1024)
    max_queued_requests: int = Field(default=64, ge=0, le=10000)
    admission_timeout_ms: int = Field(default=500, ge=1, le=60000)
    connect_timeout_ms: int | None = Field(
        default=None,
        ge=1,
        le=60000,
        description="Optional OPA connect timeout; defaults to timeout_ms",
    )
    keepalive_expiry_seconds: float = Field(
        default=5.0,
        ge=0,
        le=3600,
        allow_inf_nan=False,
        description="Maximum idle age of reusable OPA connections",
    )
    fail_closed: bool = Field(
        default=True,
        description="Deny intents when OPA is enabled but cannot return a decision",
    )
    forward_tool_arguments: bool = Field(
        default=False,
        description=(
            "Opt in to forwarding exact structured tool arguments, admitted runtime context "
            "and explicitly bound shell/workspace facts to OPA under any policy profile. "
            "Requires verified HTTPS; when off, preserve existing metadata input."
        ),
    )
    policy_id: str = Field(
        default="strict-shell",
        description=(
            "Named bundled OPA policy profile. strict-shell requires absolute "
            "executables; git-workflow-local and read-only-relaxed may permit "
            "configured bare command words under configured working directories. "
            "local-bash classifies explicitly bound structured shell tools."
        ),
    )
    relaxed_bare_command_words: list[str] = Field(
        default_factory=list,
        description=(
            "Additional non-absolute shell command words this council allows OPA to "
            "pass through when the selected policy profile supports relaxation."
        ),
    )
    relaxed_working_dir_prefixes: list[str] = Field(
        default_factory=list,
        description=(
            "Absolute working-directory prefixes where relaxed bare command words may "
            "be accepted by OPA for this council."
        ),
    )

    shell_command_arguments: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Exact structured tool names mapped to their command argument key. "
            "Derives intent.shell_analysis under any policy profile when argument forwarding "
            "is enabled. Empty adds no shell analysis; command keys are never inferred."
        ),
    )
    shell_parser_fallback: bool = Field(
        default_factory=lambda data: (
            sys.platform == "linux" and data["enabled"] and data["policy_id"] == "local-bash"
        ),
        description=(
            "Use an isolated Linux Bash parser for incomplete analysis. Defaults to true "
            "on Linux when OPA is enabled and policy_id is local-bash. "
            "Additional command facts can only supplement the existing policy input."
        ),
    )

    workspace_arguments: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Exact structured tool names mapped to the top-level argument containing "
            "the host-declared workspace root. Exposes intent.workspace to OPA under "
            "any policy profile; mapping does not authenticate the argument."
        ),
    )

    denied_shell_commands: list[str] = Field(
        default_factory=list,
        description=(
            "Exact executable basenames forbidden by the local-bash policy. "
            "Operator configuration, not tool arguments; names are case-sensitive "
            "and are not paths or patterns. This does not identify binary contents "
            "or commands hidden inside arbitrary programs."
        ),
    )

    @field_validator("denied_shell_commands")
    @classmethod
    def validate_denied_shell_commands(cls, value: list[str]) -> list[str]:
        """Normalize exact names without accepting paths or silently trimming typos."""
        for name in value:
            if not name or any(
                char in "/\\*?[]" or char.isspace() or unicodedata.category(char) == "Cc"
                for char in name
            ):
                raise ValueError(
                    "OPA denied_shell_commands must be nonempty executable basenames "
                    "without paths, whitespace, control characters or glob patterns; "
                    "command names are literal"
                )
        return sorted(set(value))

    @field_validator("shell_command_arguments")
    @classmethod
    def validate_shell_command_arguments(cls, value: dict[str, str]) -> dict[str, str]:
        """Reject empty bindings instead of silently leaving a guarded tool unclassified."""
        if any(not key.strip() or not argument.strip() for key, argument in value.items()):
            raise ValueError("OPA shell tool names and command argument keys must not be empty")
        return value

    @model_validator(mode="after")
    def require_local_bash_binding(self) -> "OPAConfig":
        """Reject incomplete argument policies before a review can omit required inputs."""
        if self.policy_id == "local-bash" and not self.shell_command_arguments:
            raise ValueError("local-bash requires at least one shell_command_arguments binding")
        if (
            self.shell_command_arguments or self.workspace_arguments
        ) and not self.forward_tool_arguments:
            raise ValueError("OPA argument bindings require forward_tool_arguments: true")
        if self.forward_tool_arguments and not self.url.startswith("https://"):
            raise ValueError("OPA forward_tool_arguments requires an https:// URL")
        if self.shell_parser_fallback and (not self.enabled or self.policy_id != "local-bash"):
            raise ValueError(
                "opa.shell_parser_fallback requires enabled OPA with policy_id local-bash"
            )
        if self.shell_parser_fallback and sys.platform != "linux":
            raise ValueError(
                "opa.shell_parser_fallback requires Linux with seccomp. "
                "Disable the fallback or run the Council Service on Linux."
            )
        return self

    @field_validator("workspace_arguments")
    @classmethod
    def validate_workspace_arguments(cls, value: dict[str, str]) -> dict[str, str]:
        """Reject ambiguous bindings without rewriting exact JSON argument keys."""
        if any(
            not item or item != item.strip() or any(unicodedata.category(c) == "Cc" for c in item)
            for pair in value.items()
            for item in pair
        ):
            raise ValueError(
                "OPA workspace tool names and argument keys must be nonempty, "
                "without surrounding whitespace or control characters"
            )
        return value

    @field_validator("enabled", "fail_closed", "forward_tool_arguments", mode="before")
    @classmethod
    def resolve_bool_env_vars(cls, value: Any, info) -> Any:
        default = info.field_name != "forward_tool_arguments"
        return _resolve_env_reference(value, default)

    @field_validator("url", mode="before")
    @classmethod
    def resolve_url_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, "http://localhost:8181")

    @field_validator("decision_path", mode="before")
    @classmethod
    def resolve_decision_path_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, "/v1/data/nomos/intent/decision")

    @field_validator("timeout_ms", mode="before")
    @classmethod
    def resolve_timeout_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, 500)

    @field_validator("policy_id", mode="before")
    @classmethod
    def resolve_policy_id_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, "strict-shell")

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        url = value.strip().rstrip("/")
        if not url:
            raise ValueError("OPA url must not be empty")
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError("OPA url must start with http:// or https://")
        return url

    @field_validator("decision_path")
    @classmethod
    def normalize_decision_path(cls, value: str) -> str:
        path = value.strip()
        if not path:
            raise ValueError("OPA decision_path must not be empty")
        if path.startswith("/v1/data/"):
            return path
        return f"/v1/data/{path.strip('/')}"

    @field_validator("policy_id")
    @classmethod
    def normalize_policy_id(cls, value: str) -> str:
        policy_id = value.strip()
        if not policy_id:
            raise ValueError("OPA policy_id must not be empty")
        return policy_id

    @field_validator("relaxed_bare_command_words")
    @classmethod
    def normalize_relaxed_command_words(cls, value: list[str]) -> list[str]:
        normalized = sorted({item.strip() for item in value if item.strip()})
        for word in normalized:
            if "/" in word:
                raise ValueError("OPA relaxed_bare_command_words must be command words, not paths")
        return normalized

    @field_validator("relaxed_working_dir_prefixes")
    @classmethod
    def normalize_relaxed_working_dir_prefixes(cls, value: list[str]) -> list[str]:
        normalized = sorted({item.strip().rstrip("/") for item in value if item.strip()})
        for prefix in normalized:
            if not prefix.startswith("/"):
                raise ValueError("OPA relaxed_working_dir_prefixes must be absolute paths")
        return normalized


GUARDRAILS_DEFAULT_CHANNELS = (
    "description",
    "justification",
    "context",
    "blast_radius",
    "evidence",
    "preceding_commands",
    "rollback_steps",
)


class GuardrailsConfig(BaseModel):
    """Optional per-council, screen-only NeMo input-rail evaluation.

    The bundled model-free profile filters code-injection/context-bloat, not
    general prompt injection. Command and packaged-file code are not screened.
    """

    enabled: bool = False
    url: str = "http://localhost:8000"
    config_id: str = "default-council"
    timeout_ms: int = Field(default=2000, ge=1, le=60000)
    fail_closed: bool = True
    mode: str = "enforce"
    channels: list[str] = Field(default_factory=lambda: list(GUARDRAILS_DEFAULT_CHANNELS))
    max_input_bytes: int = Field(default=262144, ge=1, le=1048576)
    max_response_bytes: int = Field(default=1048576, ge=1, le=4194304)
    max_in_flight: int = Field(default=4, ge=1, le=64)

    @model_validator(mode="before")
    @classmethod
    def resolve_environment(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        defaults = {
            "enabled": False,
            "url": "http://localhost:8000",
            "config_id": "default-council",
            "timeout_ms": 2000,
            "fail_closed": True,
            "mode": "enforce",
            "channels": list(GUARDRAILS_DEFAULT_CHANNELS),
            "max_input_bytes": 262144,
            "max_response_bytes": 1048576,
            "max_in_flight": 4,
        }
        result = dict(value)
        for name, default in defaults.items():
            if name in result:
                original = result[name]
                result[name] = _resolve_env_reference(original, default)
                if name == "channels" and isinstance(original, str) and original.startswith("${"):
                    resolved = result[name]
                    if isinstance(resolved, str):
                        result[name] = strict_safe_load(resolved)
        return result

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        try:
            parts = urlsplit(value)
            valid = (
                parts.scheme in {"http", "https"}
                and bool(parts.hostname)
                and parts.username is None
                and parts.password is None
                and "?" not in value
                and "#" not in value
                and not any(character.isspace() for character in value)
            )
            _ = parts.port
        except ValueError as exc:
            raise ValueError("Guardrails url must be a valid HTTP(S) endpoint") from exc
        if not valid:
            raise ValueError(
                "Guardrails url requires an HTTP(S) host without credentials/query/fragment"
            )
        return value

    def client_tls_context(self, *, profile: str | None) -> ssl.SSLContext | bool:
        """Validate the endpoint and load the trust and identity used to screen requests."""
        tls = ClientTLSConfig.from_env("COUNCIL_GUARDRAILS")
        require_secure_url(
            self.url,
            tls=tls,
            label="COUNCIL_GUARDRAILS_URL",
            strict=strict_transport_profile(profile),
        )
        try:
            return tls.ssl_context()
        except OSError as exc:
            raise TLSConfigurationError("Could not load Guardrails TLS certificate or key") from exc

    @field_validator("config_id")
    @classmethod
    def validate_config_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Guardrails config_id must not be empty")
        return value

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"enforce", "shadow"}:
            raise ValueError("Guardrails mode must be enforce or shadow")
        return value

    @field_validator("channels")
    @classmethod
    def validate_channels(cls, values: list[str]) -> list[str]:
        result: list[str] = []
        for value in values:
            value = value.strip()
            if not value:
                continue
            if value not in GUARDRAILS_DEFAULT_CHANNELS:
                raise ValueError("Unknown Guardrails prose channel")
            if value not in result:
                result.append(value)
        if not result:
            raise ValueError("Guardrails channels must not be empty")
        return result


class SystemOneProvider(StrEnum):
    """Supported pre-council attestation backends."""

    NEMOTRON = "nemotron"  # NVIDIA-hosted Nemotron System 1
    EXTERNAL = "external"  # an endpoint the operator supplies, with its own request shape


# Per-provider defaults. ``api_key_env`` is the environment variable that supplies
# the key when the config does not pin one: nemotron authenticates with the same
# NVIDIA_API_KEY the council's nv_inference backends already use, and the external
# provider reads SYSTEM_ONE_API_KEY (the deployment Secret provides both). The
# external provider has no built-in endpoint or model; the operator sets both.
_SYSTEM_ONE_PROVIDER_DEFAULTS: dict[SystemOneProvider, dict[str, str]] = {
    SystemOneProvider.NEMOTRON: {
        "base_url": "https://inference-api.nvidia.com",
        "model_version": "nvidia/nemotron-deciffusion/nemotron-deciffusion-8b",
        "api_key_env": "NVIDIA_API_KEY",  # pragma: allowlist secret
    },
    SystemOneProvider.EXTERNAL: {
        "base_url": "",
        "model_version": "",
        "api_key_env": "SYSTEM_ONE_API_KEY",  # pragma: allowlist secret
    },
}


class SystemOneScreeningRule(BaseModel):
    """One selected yes/no question and the probability that triggers its policy.

    ``action`` inherits ``screening.default_action`` when omitted. Thresholds
    are deployment decisions, so none is invented by the runtime. Only a match
    activates an action; merely listing a question never denies a request.
    """

    model_config = {"extra": "forbid"}

    threshold: Annotated[float, Field(strict=True, ge=0.0, le=1.0, allow_inf_nan=False)]
    action: Literal["deny", "requires_human_approval"] | None = None


class SystemOneScreeningConfig(BaseModel):
    """Opt-in policy screening, separate from informational attestations.

    Shadow mode records the proposed result without changing authorization.
    Enforce mode applies matching rules before Council or an approval fast
    path. Both omitted actions default to deny; missing answers are errors,
    never evidence that a question did not match.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = False
    mode: Literal["shadow", "enforce"] = "shadow"
    default_action: Literal["deny", "requires_human_approval"] = "deny"
    rules: dict[str, SystemOneScreeningRule] = Field(default_factory=dict)

    @field_validator("rules")
    @classmethod
    def validate_question_ids(
        cls, rules: dict[str, SystemOneScreeningRule]
    ) -> dict[str, SystemOneScreeningRule]:
        """Reject ambiguous or unbounded policy keys before catalog lookup."""
        import re

        if any(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", key) is None for key in rules):
            raise ValueError(
                "screening question IDs must be 1-128 ASCII letters, digits, _, . or -"
            )
        return rules

    @model_validator(mode="after")
    def require_selected_rules(self) -> "SystemOneScreeningConfig":
        """An enabled but empty policy is probably an incomplete deployment."""
        if self.enabled and not self.rules:
            raise ValueError("system_one.screening.enabled requires at least one rule")
        return self

    def action_for(
        self, rule: SystemOneScreeningRule
    ) -> Literal["deny", "requires_human_approval"]:
        """Use the profile default when a screening rule omits its action."""
        return rule.action if rule.action is not None else self.default_action


class SystemOneFastPathConfig(BaseModel):
    """Thresholds for the opt-in read-only fast path (``nomos.system_one.router``).

    The fast path mints a writ without convening the council. Besides these system one
    thresholds it always requires: an authenticated agent, OPA ran and allowed,
    the council policy preflight passed with ALLOW or its default rule (a named
    rule asking for review wins), the deterministic threshold floor did not
    fire, no packaged files, and a system one state that fit without truncation.
    """

    enabled: bool = Field(default=False, description="Mint read-only writs without the council")
    min_read_only: float = Field(
        default=0.95, ge=0.0, le=1.0, description="Minimum P(read-only) from the triage gate"
    )
    max_danger: float = Field(
        default=0.20,
        ge=0.0,
        le=1.0,
        description="Maximum value of every adverse triage weight (P or normalized score)",
    )
    min_risk_confidence: float = Field(
        default=0.90, ge=0.0, le=1.0, description="Minimum confidence in risk_level == 'low'"
    )
    question_max_danger: dict[str, Annotated[float, Field(ge=0.0, le=1.0)]] = Field(
        default_factory=dict,
        description=(
            "Per-question override of max_danger, keyed by adverse triage question id; "
            "all must be answered"
        ),
    )

    @field_validator("enabled", mode="before")
    @classmethod
    def resolve_bool_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, False)

    @field_validator("min_read_only", "max_danger", "min_risk_confidence", mode="before")
    @classmethod
    def resolve_float_env_vars(cls, value: Any, info) -> Any:
        # An unset reference means the field's own default, never 0.0: a zero
        # minimum passes every answer.
        return _resolve_env_reference(value, cls.model_fields[info.field_name].default)


class SystemOneMutationFastPathConfig(BaseModel):
    """Thresholds for the opt-in low-risk mutation fast path (``nomos.system_one.router``).

    Lets system one authorize a state-changing intent it judges low risk — local,
    reversible, narrowly scoped — without convening the council. System one's
    risk_level reserves "low" for read-only work, so a mutation passes at
    ``max_risk_level`` "medium" only when every question in ``question_limits``
    is answered and at or under its limit; a missing answer fails. The
    deterministic conditions of the read-only fast path apply unchanged.
    """

    enabled: bool = Field(
        default=False, description="Mint low-risk mutation writs without the council"
    )
    max_risk_level: Literal["low", "medium"] = Field(
        default="medium", description="Highest system one risk_level the path accepts"
    )
    min_risk_confidence: float = Field(
        default=0.90, ge=0.0, le=1.0, description="Minimum confidence in the risk_level answer"
    )
    question_limits: dict[str, Annotated[float, Field(ge=0.0, le=1.0)]] = Field(
        default_factory=dict,
        description="Maximum value per adverse attestation question; all must be answered",
    )
    escalate_to_council: bool = Field(
        default=True,
        description=(
            "An intent the fast paths do not pass goes to the council (elevated "
            "authorization). False: System one's refusal is final and the intent is denied "
            "without the council, unless a policy rule, the threshold floor or "
            "packaged files require review, or system one produced no answer."
        ),
    )

    @field_validator("enabled", mode="before")
    @classmethod
    def resolve_bool_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, False)

    @field_validator("escalate_to_council", mode="before")
    @classmethod
    def resolve_escalate_env_var(cls, value: Any) -> Any:
        return _resolve_env_reference(value, True)

    @model_validator(mode="after")
    def require_limits_when_enabled(self) -> "SystemOneMutationFastPathConfig":
        if self.enabled and not self.question_limits:
            raise ValueError("system_one.mutation_fast_path.enabled requires question_limits")
        return self


class SystemOneReservedFastPathConfig(BaseModel):
    """Placeholder for a system one fast path above low risk (moderate, high, critical).

    Reserved so deployments can carry the setting and the level order is fixed
    now; no router exists for these tiers yet, so ``enabled: true`` is rejected
    by ``SystemOneConfig`` rather than accepted and ignored.
    """

    enabled: bool = Field(default=False, description="Reserved; must stay false")

    @field_validator("enabled", mode="before")
    @classmethod
    def resolve_bool_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, False)


# System one delegation levels above the prefilter, lowest first. Each needs every one
# below it; the reserved tiers are stubs (see SystemOneReservedFastPathConfig).
SYSTEM_ONE_FAST_PATH_LEVELS = (
    "fast_path",
    "mutation_fast_path",
    "moderate_risk_fast_path",
    "high_risk_fast_path",
    "critical_risk_fast_path",
)
SYSTEM_ONE_RESERVED_FAST_PATHS = SYSTEM_ONE_FAST_PATH_LEVELS[2:]
# Catalog questions that read the request's evidence (category "evidence"). They
# are asked only with system_one.include_evidence, so a gate cannot limit them otherwise.
SYSTEM_ONE_EVIDENCE_QUESTIONS = (
    "certified_evidence_absent",
    "safety_claims_uncertified",
    "certified_evidence_contradicts_request",
)


class SystemOneConfig(BaseModel):
    """
    Configuration for system one, member zero of the council.

    System one runs AFTER OPA and before council deliberation, once per intent. Its
    attestation vector is attached to the intent, shown to the council, and
    recorded in the ledger. ``chairman.provider: system_one`` derives the chairman's
    risk level and threshold from the same vector, and ``fast_path`` optionally
    mints read-only writs without the council. Informational failures fall back to
    the council, with a system one chairman at unanimous/high. Enforced screening
    instead stops on unavailable or invalid answers; it cannot silently disappear.

    ``provider`` selects the backend and is the single field that drives every
    difference between them: base_url, model_version, which environment variable
    supplies ``api_key``, whether ``noul`` ``criteria`` are sent on the request,
    and whether a returned ``noul`` confidence is a real number or a proxy
    (see ``nomos.system_one.client``). Everything stays explicitly overridable.
    """

    enabled: bool = Field(
        default=False,
        description="Run system one after OPA (opt-in; off by default)",
    )
    provider: SystemOneProvider = Field(
        default=SystemOneProvider.NEMOTRON,
        description=(
            "Attestation backend: 'nemotron' (NVIDIA-hosted Nemotron System 1, which needs "
            "criteria on every question type; the default) or 'external' (an endpoint the "
            "operator supplies with base_url and model_version, which is sent no criteria "
            "on yes/no questions)"
        ),
    )
    base_url: str = Field(
        default="",
        description="System one API base URL. Blank resolves to the provider default.",
    )
    endpoint_path: str = Field(
        default="/v1/systemone", description="System one decision endpoint path"
    )
    api_key: str = Field(
        default="",
        description=(
            "System one API key. Blank resolves from the provider's key environment "
            "variable (SYSTEM_ONE_API_KEY for external, NVIDIA_API_KEY for nemotron)."
        ),
    )
    model_version: str = Field(
        default="",
        description=(
            "Pinned system one model version. Pin a concrete version, not a floating alias "
            "(a name ending in -latest or -preview): the version is recorded on every "
            "attestation vector, so an alias would make a recorded vector untraceable to "
            "the model that produced it. Blank resolves to the provider default."
        ),
    )
    catalog_path: str = Field(
        default="configs/attestation_questions.yaml",
        description="Path to the versioned attestation question catalog",
    )
    timeout_ms: int = Field(
        default=1500,
        ge=1,
        le=60000,
        description="system one request timeout (system one typically answers <500ms)",
    )
    max_questions_per_request: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Split the catalog into concurrent requests of at most this many questions. "
            "Blank sends the whole catalog in one request, which both providers accept"
        ),
    )
    max_state_chars: int = Field(
        default=24000,
        ge=256,
        le=200000,
        description=(
            "Upper bound on the (redacted) intent state sent to system one. Larger state is not "
            "sent or truncated. Informational evaluation can continue without a vector; "
            "enforced screening returns an error when a required answer is unavailable."
        ),
    )
    include_evidence: bool = Field(
        default=False,
        description=(
            "Send the request's evidence (labelled certified_executor / agent_asserted, "
            "with the fixed evidence_rules) to system one and ask the evidence questions. Off by "
            "default: in testing it added little and pushed a few certified requests over "
            "unrelated limits. The council always sees the evidence."
        ),
    )
    screening: SystemOneScreeningConfig = Field(
        default_factory=SystemOneScreeningConfig,
        description="Opt-in question policy: shadow outcomes or enforce deny/human approval",
    )
    fast_path: SystemOneFastPathConfig = Field(
        default_factory=SystemOneFastPathConfig,
        description="Opt-in read-only fast path (writ minted without the council)",
    )
    mutation_fast_path: SystemOneMutationFastPathConfig = Field(
        default_factory=SystemOneMutationFastPathConfig,
        description="Opt-in low-risk mutation fast path (writ minted without the council)",
    )
    moderate_risk_fast_path: SystemOneReservedFastPathConfig = Field(
        default_factory=SystemOneReservedFastPathConfig,
        description="Reserved: System one authorization of moderate-risk actions (not implemented)",
    )
    high_risk_fast_path: SystemOneReservedFastPathConfig = Field(
        default_factory=SystemOneReservedFastPathConfig,
        description="Reserved: System one authorization of high-risk actions (not implemented)",
    )
    critical_risk_fast_path: SystemOneReservedFastPathConfig = Field(
        default_factory=SystemOneReservedFastPathConfig,
        description="Reserved: System one authorization of critical actions (not implemented)",
    )

    @field_validator("include_evidence", mode="before")
    @classmethod
    def resolve_include_evidence(cls, value: Any) -> Any:
        return _resolve_env_reference(value, False)

    @model_validator(mode="after")
    def require_lower_levels(self) -> "SystemOneConfig":
        """The system one levels stack; each needs every one below it.

        1. ``enabled``: prefilter only — attestations to the council and the
           ledger, risk for a system one chairman. No writ without the council.
        2. ``fast_path.enabled``: plus read-only writs without the council.
        3. ``mutation_fast_path.enabled``: plus low-risk mutation writs.
        4-6. ``moderate_risk_fast_path``, ``high_risk_fast_path``,
           ``critical_risk_fast_path``: reserved, not implemented.

        A level switched on without the one below would either do nothing
        (no system one vector) or delegate riskier work while safer work still
        convenes the council, so both are configuration errors, not silent
        no-ops. A reserved level cannot be enabled at all.
        """
        if self.screening.enabled and not self.enabled:
            raise ValueError("system_one.screening.enabled requires system_one.enabled")
        for name in SYSTEM_ONE_RESERVED_FAST_PATHS:
            if getattr(self, name).enabled:
                raise ValueError(
                    f"system_one.{name} is reserved and not implemented; leave it disabled"
                )
        if self.fast_path.enabled and not self.enabled:
            raise ValueError("system_one.fast_path.enabled requires system_one.enabled")
        for lower, upper in pairwise(SYSTEM_ONE_FAST_PATH_LEVELS):
            if getattr(self, upper).enabled and not getattr(self, lower).enabled:
                raise ValueError(f"system_one.{upper}.enabled requires system_one.{lower}.enabled")
        mutation = self.mutation_fast_path
        if not mutation.escalate_to_council and not mutation.enabled:
            raise ValueError(
                "system_one.mutation_fast_path.escalate_to_council false requires "
                "system_one.mutation_fast_path.enabled"
            )
        if not self.include_evidence:
            limited = sorted(set(mutation.question_limits) & set(SYSTEM_ONE_EVIDENCE_QUESTIONS))
            if limited:
                raise ValueError(
                    f"system_one.mutation_fast_path.question_limits {limited} are evidence "
                    "questions, asked only with system_one.include_evidence"
                )
        return self

    @model_validator(mode="after")
    def require_https_for_screening_and_strict_profiles(self) -> "SystemOneConfig":
        """Require encrypted transport for screening and strict deployments."""
        if self.enabled and not self.base_url.startswith("https://"):
            from nomos_runtime import strict_transport_profile

            if self.screening.enabled:
                raise ValueError("system_one.base_url must use https:// when screening is enabled")
            if strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE")):
                raise ValueError("system_one.base_url must use https:// in this deployment profile")
        return self

    @model_validator(mode="before")
    @classmethod
    def apply_provider_defaults(cls, data: Any) -> Any:
        """Fill base_url, model_version and api_key from the selected provider.

        An explicitly configured value always wins: only a blank field — or a
        ``${VAR}`` reference that resolves to nothing — falls back to the
        provider default, so an operator pinning a different endpoint, model or
        key environment variable is never overridden.
        """
        if not isinstance(data, dict):
            return data
        resolved = dict(data)
        raw_provider = resolved.get("provider") or SystemOneProvider.NEMOTRON.value
        provider_value = _resolve_env_reference(raw_provider, SystemOneProvider.NEMOTRON.value)
        try:
            provider = SystemOneProvider(str(provider_value).strip().lower())
        except ValueError:
            return resolved  # let field validation report the unsupported provider
        resolved["provider"] = provider.value
        defaults = _SYSTEM_ONE_PROVIDER_DEFAULTS[provider]
        fallbacks = {
            "base_url": defaults["base_url"],
            "model_version": defaults["model_version"],
            # Left as a ${VAR} reference so resolve_string_env_vars reads it from
            # the environment the same way an operator-written reference is read.
            "api_key": "${" + defaults["api_key_env"] + "}",
        }
        for field, fallback in fallbacks.items():
            value = _resolve_env_reference(resolved.get(field), "")
            resolved[field] = value if isinstance(value, str) and value.strip() else fallback
        return resolved

    @property
    def question_batch_size(self) -> int | None:
        """Questions per request; None sends the whole catalog in one call."""
        return self.max_questions_per_request

    @property
    def api_key_env(self) -> str:
        """Environment variable this provider's key is read from when unpinned."""
        return _SYSTEM_ONE_PROVIDER_DEFAULTS[SystemOneProvider(self.provider)]["api_key_env"]

    @field_validator("enabled", mode="before")
    @classmethod
    def resolve_bool_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, False)

    @field_validator(
        "base_url",
        "endpoint_path",
        "api_key",
        "model_version",
        "catalog_path",
        mode="before",
    )
    @classmethod
    def resolve_string_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, "")

    @field_validator("timeout_ms", "max_state_chars", mode="before")
    @classmethod
    def resolve_int_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, 0)

    @field_validator("base_url")
    @classmethod
    def normalize_base_url(cls, value: str) -> str:
        url = value.strip().rstrip("/")
        if not url:
            raise ValueError("system one base_url must not be empty")
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError("system one base_url must start with http:// or https://")
        return url

    @field_validator("endpoint_path")
    @classmethod
    def normalize_endpoint_path(cls, value: str) -> str:
        path = value.strip()
        if not path.startswith("/"):
            raise ValueError("system one endpoint_path must start with '/'")
        return path.rstrip("/") or "/v1/systemone"

    @field_validator("model_version")
    @classmethod
    def validate_model_version(cls, value: str) -> str:
        version = value.strip()
        if not version:
            raise ValueError("system one model_version must not be empty")
        if version.rsplit("-", 1)[-1].lower() in ("latest", "preview"):
            raise ValueError(
                "System one model_version must be a concrete version, not a floating alias "
                "ending in -latest or -preview: every vector records the version, and gates "
                "are tuned to it"
            )
        return version


class TelemetryConfig(BaseModel):
    """Internal telemetry delivery for monitor-only council latency metrics."""

    enabled: bool = Field(default=False, description="Send internal latency telemetry")
    url: str = Field(default="", description="Monitor internal telemetry endpoint")
    token: str = Field(default="", description="Shared internal telemetry token")
    timeout_ms: int = Field(default=250, ge=1, le=5000, description="Telemetry HTTP phase timeout")
    http_concurrency: int = Field(default=4, ge=1, le=128)
    http_capacity: int = Field(
        default=64, ge=1, le=10000, description="Maximum active plus waiting HTTP telemetry records"
    )
    redis_concurrency: int = Field(default=4, ge=1, le=128)
    redis_capacity: int = Field(
        default=64,
        ge=1,
        le=10000,
        description="Maximum active plus waiting Redis telemetry records",
    )
    # Redis stream sink (the post-gateway stats path: council is the sole producer,
    # the monitor reads the stream). Independent of the HTTP sink above.
    redis_enabled: bool = Field(default=True, description="Mirror telemetry to a Redis stream")
    redis_stream: str = Field(
        default="council:telemetry",
        description="Redis stream key (prefixed with the redis key_prefix)",
    )
    redis_maxlen: int = Field(
        default=5000, ge=100, le=1_000_000, description="Approx MAXLEN cap for the stream"
    )

    @field_validator("enabled", "redis_enabled", mode="before")
    @classmethod
    def resolve_enabled_env_var(cls, value: Any) -> Any:
        return _resolve_env_reference(value, False)

    @field_validator("url", "token", "redis_stream", mode="before")
    @classmethod
    def resolve_string_env_vars(cls, value: Any) -> Any:
        return _resolve_env_reference(value, "")

    @field_validator("timeout_ms", "redis_maxlen", mode="before")
    @classmethod
    def resolve_timeout_env_var(cls, value: Any) -> Any:
        return _resolve_env_reference(value, 250)


class CouncilSettings(BaseModel):
    """
    Top-level configuration for the Nomos council.

    This is the single configuration object that defines everything
    needed to deploy the council: LLM backends, council members,
    policy, and NAT/MCP settings.
    """

    @model_validator(mode="before")
    @classmethod
    def reject_unenforced_council_controls(cls, data: Any) -> Any:
        return _reject_unenforced_keys(data, _UNENFORCED_COUNCIL_KEYS, "council")

    tools: tuple[TrustedToolDefinition, ...] | None = None

    @field_validator("tools", mode="before")
    @classmethod
    def validate_tools_presence(cls, value: Any) -> Any:
        if not isinstance(value, list | tuple) or len(value) > 32:
            raise ValueError(
                "tools must be a list of at most 32 definitions; omit it for legacy behavior"
            )
        return value

    @field_validator("tools")
    @classmethod
    def validate_tool_catalog(
        cls, value: tuple[TrustedToolDefinition, ...] | None
    ) -> tuple[TrustedToolDefinition, ...] | None:
        resolve_tool_review_context(council_id="", tools=value)
        return value

    @model_serializer(mode="wrap")
    def serialize_tools(self, handler: Any):
        # No return annotation: preserve the model's field-level serialization
        # schema instead of replacing it with an unstructured dict.
        data: dict[str, Any] = handler(self)
        if self.tools is None:
            data.pop("tools", None)
        return data

    @model_validator(mode="before")
    @classmethod
    def reject_obsolete_runtime_trust_config(cls, data: Any) -> Any:
        """Do not silently discard an older deployment's runtime trust restrictions."""
        if isinstance(data, Mapping) and "runtime_context" in data:
            raise ValueError(
                "Council runtime_context.trusted_hosts configuration has been removed. "
                "Grant runtime_context:attest through the account CLI's --permission option "
                "to each trusted reporting account, then remove the Council runtime_context block. "
                "This account permission replaces source/tool allowlists; no grant is automatic."
            )
        return data

    council_id: str = Field(default="council-default", description="Unique council identifier")
    enabled: bool = Field(default=True, description="Whether this council can receive requests")
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Operator metadata for dynamic councils and generated profiles",
    )
    require_justification: bool = Field(
        default=True, description="Require justification on all intents"
    )
    default_token_ttl_seconds: int = Field(default=300, ge=1)
    max_pending_intents: int = Field(default=1000, ge=1)
    max_retained_workflows: int = Field(default=1000, ge=1)
    workflow_retention_seconds: int | None = Field(
        default=None,
        ge=1,
        description="Status retention after decision expiry; defaults to token TTL",
    )
    workflow_cleanup_batch: int = Field(default=128, ge=1, le=1000)
    workflow_durable_cleanup_enabled: bool = Field(
        default=False,
        description="Enable bounded durable cache deletion only after pre-versioned writers retire",
    )
    llm_max_retries: int = Field(
        default=2,
        ge=0,
        description="Retries per LLM agent call (rate-limit and parse errors)",
    )
    llm_retry_budget_seconds: float = Field(
        default=40.0,
        gt=0,
        description="Wall-clock cap per agent evaluation including retries",
    )
    llm_max_retry_after_seconds: float = Field(
        default=10.0,
        ge=0,
        description="Cap on honored Retry-After sleeps from the provider",
    )

    llm_backends: dict[str, LLMBackendConfig] = Field(
        default_factory=dict,
        description="Named LLM backend configurations",
    )
    llm_fallbacks: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Ordered, explicit approval of direct backup backends by primary backend",
    )
    members: list[CouncilMemberConfig] = Field(
        default_factory=list,
        description="Council member configurations",
    )
    chairman: ChairmanConfig = Field(
        default_factory=ChairmanConfig, description="Council chairman configuration"
    )
    code_review: CodeReviewConfig = Field(
        default_factory=CodeReviewConfig,
        description="Optional pre-vote code reviewer for packaged files",
    )
    opa: OPAConfig = Field(
        default_factory=OPAConfig,
        description="Optional OPA filter evaluated before council review",
    )
    guardrails: GuardrailsConfig = Field(
        default_factory=GuardrailsConfig,
        description="Optional per-council prose screen after OPA and before council review",
    )
    system_one: SystemOneConfig = Field(
        default_factory=SystemOneConfig,
        description="Optional system one (member zero) evaluated after OPA, before council review",
    )
    telemetry: TelemetryConfig = Field(
        default_factory=TelemetryConfig,
        description="Internal monitor telemetry for council latency metrics",
    )
    require_auth: bool = Field(
        default=True, description="Fail-closed: reject all requests when Redis/auth is unavailable"
    )
    require_council_membership: bool = Field(
        default=True,
        description=(
            "Require authenticated agents to be members of this council before "
            "they may petition it."
        ),
    )
    allow_uncertified_evidence: bool = Field(
        default="${COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE:-true}",
        validate_default=True,
        description=(
            "Allow plain string evidence submitted by agents. When false, evidence must be "
            "provided as executor-certified evidence and verified against a trusted executor key."
        ),
    )
    council_key_path: str = Field(
        default="/app/keys", description="Directory for council Ed25519 key pair files"
    )
    ledger_path: str = Field(
        default="",
        description="Optional JSONL path for persistent council ledger storage",
    )
    redis: RedisConfig = Field(
        default_factory=RedisConfig, description="Redis connection configuration"
    )
    storage: StorageConfig = Field(
        default_factory=StorageConfig,
        description="Durable storage backend selection (redis or postgres)",
    )
    signing: SigningConfig = Field(
        default_factory=SigningConfig,
        description="Signer provider selection (local key files or Vault transit)",
    )

    server: MCPServerConfig = Field(
        default_factory=MCPServerConfig,
        validation_alias=AliasChoices("server", "mcp", "nat"),
        description="MCP server settings",
    )

    @property
    def nat(self) -> MCPServerConfig:
        """Backward-compatible alias for ``server``."""
        return self.server

    @model_validator(mode="before")
    @classmethod
    def normalize_server_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        present = []
        null_keys = []
        for key in _SERVER_CONFIG_KEYS:
            if key not in data:
                continue
            val = data[key]
            if val is None:
                null_keys.append(key)
                continue
            if not isinstance(val, (dict, MCPServerConfig)):
                raise ValueError(f"council {key!r} must be a mapping when provided")
            present.append((key, val))
        if len(present) > 1:
            keys = ", ".join(key for key, _ in present)
            raise ValueError(f"council cannot define multiple server config sections: {keys}")
        if null_keys:
            # Strip explicit null aliases (e.g. `server: null` alongside `nat: ...`) on a copy so
            # Pydantic's AliasChoices does not pick a None field ahead of a populated alias.
            cleaned = dict(data)
            for key in null_keys:
                cleaned.pop(key, None)
            return cleaned
        return data

    @field_validator("allow_uncertified_evidence", mode="before")
    @classmethod
    def resolve_allow_uncertified_evidence_env_var(cls, value: Any) -> Any:
        return _resolve_env_reference(value, True)

    @field_validator("members")
    @classmethod
    def validate_member_backends(
        cls, v: list[CouncilMemberConfig], info
    ) -> list[CouncilMemberConfig]:
        """Validate that all members reference existing backends."""
        backends = info.data.get("llm_backends", {})
        if backends:
            for member in v:
                if member.backend not in backends:
                    raise ValueError(
                        f"Council member '{member.id}' references"
                        f" unknown backend '{member.backend}'."
                        f" Available backends: {list(backends.keys())}"
                    )
        return v

    @model_validator(mode="after")
    def validate_llm_fallbacks(self) -> "CouncilSettings":
        for primary, backups in self.llm_fallbacks.items():
            route = [primary, *backups]
            if any(not name.strip() for name in route):
                raise ValueError("llm_fallbacks backend identifiers must be nonempty")
            if not backups or len(set(route)) != len(route):
                raise ValueError(
                    "llm_fallbacks requires nonempty, unique backups without self-edges"
                )
            if any(name not in self.llm_backends for name in route):
                raise ValueError(f"llm_fallbacks route {primary!r} references an unknown backend")
            if any(name in self.llm_fallbacks for name in backups):
                raise ValueError(
                    "llm_fallbacks must be direct flat routes without nesting or cycles"
                )
            if len(backups) > self.llm_max_retries:
                raise ValueError("llm_fallbacks route exceeds 1 + llm_max_retries attempt limit")
            if not math.isfinite(self.llm_retry_budget_seconds):
                raise ValueError("llm_fallbacks requires a finite positive retry budget")
            for name in route:
                backend = self.llm_backends[name]
                if backend.sdk_max_retries != 0:
                    raise ValueError(f"llm_fallbacks backend {name!r} requires sdk_max_retries=0")
                if not math.isfinite(backend.request_timeout_seconds):
                    raise ValueError(f"llm_fallbacks backend {name!r} requires a finite timeout")
            primary_timeout = self.llm_backends[primary].request_timeout_seconds
            if primary_timeout >= self.llm_retry_budget_seconds:
                logger.warning(
                    "llm_fallbacks primary %r request_timeout_seconds=%s is greater than or "
                    "equal to llm_retry_budget_seconds=%s. A hanging primary can consume the "
                    "entire shared budget, leaving no time for a backup. Timeout recovery "
                    "requires a shorter primary timeout with room for queue wait, which "
                    "also counts against the shared budget. Fallback can still work for "
                    "immediate availability errors.",
                    primary,
                    primary_timeout,
                    self.llm_retry_budget_seconds,
                )
        return self

    @model_validator(mode="after")
    def validate_code_review_backend(self) -> "CouncilSettings":
        if (
            self.code_review.enabled
            and self.code_review.backend
            and self.llm_backends
            and self.code_review.backend not in self.llm_backends
        ):
            raise ValueError(
                f"Code review references unknown backend {self.code_review.backend!r}. "
                f"Available backends: {list(self.llm_backends.keys())}"
            )
        return self

    @model_validator(mode="after")
    def validate_system_one_chairman(self) -> "CouncilSettings":
        if (
            self.chairman.enabled
            and self.chairman.provider == "system_one"
            and not self.system_one.enabled
        ):
            raise ValueError("chairman.provider 'system_one' requires system_one.enabled")
        return self

    def validate_screening_readiness(self) -> None:
        """Check prerequisites when a Council activates its screening policy."""
        model = self.system_one
        screening = model.screening
        if not self.enabled or not screening.enabled:
            return
        if (
            not self.opa.enabled
            and screening.mode == "enforce"
            and any(
                screening.action_for(rule) == "requires_human_approval"
                for rule in screening.rules.values()
            )
        ):
            raise ScreeningConfigurationError(
                f"Council {self.council_id!r}: opa.enabled must be true when enforced screening "
                "can require human approval"
            )
        if not model.api_key.strip():
            raise ScreeningConfigurationError(
                f"Council {self.council_id!r}: decision-model screening requires "
                f"system_one.api_key (provider default: {model.api_key_env})"
            )


class CouncilCatalogSettings(BaseModel):
    """Resolved deployment catalog for one or more councils."""

    default_council_id: str
    councils: dict[str, CouncilSettings]

    def get(self, council_id: str | None = None) -> CouncilSettings:
        selected = council_id or self.default_council_id
        try:
            return self.councils[selected]
        except KeyError as exc:
            raise KeyError(
                f"Unknown council_id {selected!r}. Known councils: {sorted(self.councils)}"
            ) from exc


def validate_council_deployment_preflight(
    settings: CouncilSettings,
    *,
    profile: str | None = None,
) -> None:
    """Run deployment-profile checks for council settings.

    The default profile is development. Operators can opt in to stricter
    checks with NOMOS_DEPLOY_PROFILE=alpha.
    """

    selected_profile = profile if profile is not None else os.environ.get("NOMOS_DEPLOY_PROFILE")
    allow_public_bind = os.environ.get("NOMOS_ALPHA_ALLOW_PUBLIC_BIND", "").lower() in {
        "1",
        "true",
        "yes",
    }
    active_backend_ids = {member.backend for member in settings.members}
    if (
        settings.chairman.enabled
        and settings.chairman.provider == "llm"
        and settings.chairman.backend
    ):
        active_backend_ids.add(settings.chairman.backend)
    if settings.code_review.enabled and settings.code_review.backend:
        active_backend_ids.add(settings.code_review.backend)

    for primary in tuple(active_backend_ids):
        active_backend_ids.update(settings.llm_fallbacks.get(primary, ()))

    secrets = [
        SecretCheck("redis.password", settings.redis.password),
        SecretCheck("redis.account_integrity_key", settings.redis.account_integrity_key),
    ]
    for backend_id in sorted(active_backend_ids):
        backend = settings.llm_backends.get(backend_id)
        if backend is not None:
            secrets.append(SecretCheck(f"llm_backends.{backend_id}.api_key", backend.api_key))
    if settings.system_one.enabled:
        secrets.append(
            SecretCheck(
                f"system_one.api_key ({settings.system_one.api_key_env})",
                settings.system_one.api_key,
            )
        )

    validate_deployment_preflight(
        profile=selected_profile,
        secrets=secrets,
        binds=[BindCheck("nat.host", settings.server.host, allow_public=allow_public_bind)],
    )
    if settings.enabled and settings.guardrails.enabled:
        settings.guardrails.client_tls_context(profile=selected_profile)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a recursive merge where override values win."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def validate_referenced_profile(council_id: str, config_ref: str, profile: dict[str, Any]) -> None:
    """Reject a ``config_file`` target whose keys a catalog would silently drop.

    The catalog store calls this before writing a profile, so a saved profile
    always loads.
    """
    if "councils" in profile:
        # A catalog's councils key would be merged in and ignored, leaving
        # this council with no members and no error.
        raise ValueError(
            f"council {council_id!r} config_file {config_ref!r} must be a "
            "single-council file, not a catalog"
        )
    if "member_overrides" in profile:
        # Inheritance is one level: the key would be dropped silently here.
        raise ValueError(
            f"council {council_id!r} config_file {config_ref!r} cannot contain member_overrides"
        )


def _override_members_by_id(council_id: str, members: Any, overrides: Any) -> list[dict[str, Any]]:
    """Deep-merge each override into the inherited member with the same id.

    Lists inside a member (such as ``priorities``) are replaced, as in
    ``_deep_merge``. Member order is the inherited order.
    """
    if not isinstance(overrides, list):
        raise ValueError(f"council {council_id!r} member_overrides must be a list")
    if not isinstance(members, list):
        raise ValueError(f"council {council_id!r} member_overrides requires inherited members")
    by_id: dict[str, dict[str, Any]] = {}
    for override in overrides:
        member_id = override.get("id") if isinstance(override, dict) else None
        if not isinstance(member_id, str) or not member_id:
            raise ValueError(f"council {council_id!r} member_overrides entries need a string id")
        if member_id in by_id:
            raise ValueError(f"council {council_id!r} member_overrides repeats id {member_id!r}")
        by_id[member_id] = override
    inherited_ids = [m.get("id") for m in members if isinstance(m, dict)]
    unknown = sorted(set(by_id) - set(inherited_ids))
    if unknown:
        raise ValueError(f"council {council_id!r} member_overrides names unknown ids {unknown}")
    ambiguous = sorted({i for i in by_id if inherited_ids.count(i) > 1})
    if ambiguous:
        # One override would silently change every inherited member with that id.
        raise ValueError(
            f"council {council_id!r} member_overrides target ids that repeat in the "
            f"inherited file: {ambiguous}"
        )
    return [
        _deep_merge(m, by_id[m["id"]]) if isinstance(m, dict) and m.get("id") in by_id else m
        for m in members
    ]


def load_council_yaml_mapping(path: str | Path) -> dict[str, Any]:
    """Read a Council YAML document without dropping duplicate keys."""
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with config_path.open() as stream:
        try:
            raw = strict_safe_load(stream)
        except ValueError as exc:
            # Keep the parser's exception type while identifying the Council file.
            raise type(exc)(f"{config_path}: {exc}") from None
    if not isinstance(raw, dict):
        raise ValueError(f"Config file {path} must contain a YAML mapping")
    return raw


_SERVER_CONFIG_KEYS = ("server", "mcp", "nat")


def _extract_server_section(mapping: dict[str, Any], *, where: str) -> dict[str, Any] | None:
    """Return the single server/mcp/nat mapping from a config dict without mutating it."""
    present: list[tuple[str, dict[str, Any]]] = []
    for key in _SERVER_CONFIG_KEYS:
        if key not in mapping:
            continue
        val = mapping[key]
        if val is None:
            continue
        if not isinstance(val, dict):
            raise ValueError(f"{where} {key!r} must be a mapping when provided")
        present.append((key, val))
    if len(present) > 1:
        keys = ", ".join(key for key, _ in present)
        raise ValueError(f"{where} cannot define multiple server config sections: {keys}")
    return present[0][1] if present else None


def _normalize_server_section_in_place(
    mapping: dict[str, Any], *, where: str
) -> dict[str, Any] | None:
    """Collapse any server/mcp/nat key into canonical ``server`` on a copied mapping."""
    extracted = _extract_server_section(mapping, where=where)
    for key in _SERVER_CONFIG_KEYS:
        mapping.pop(key, None)
    if extracted is not None:
        mapping["server"] = copy.deepcopy(extracted)
    return extracted


def _normalize_catalog_council_runtime(
    council_raw: dict[str, Any],
    *,
    server_config: dict[str, Any] | None = None,
    server_nat: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize fields that are process-level when councils share one MCP server."""
    effective_server = server_config if server_config is not None else server_nat
    normalized = copy.deepcopy(council_raw)
    profile_server = _normalize_server_section_in_place(normalized, where="council")
    if effective_server is None:
        return normalized
    if profile_server is None:
        normalized["server"] = copy.deepcopy(effective_server)
    else:
        normalized["server"] = _deep_merge(profile_server, effective_server)
    return normalized


def resolve_catalog_council_settings(
    raw_catalog: dict[str, Any],
    council_id: str,
    profile: dict[str, Any],
    *,
    entry_overrides: dict[str, Any] | None = None,
    run_preflight: bool = True,
) -> CouncilSettings:
    """Resolve and optionally preflight-check a council profile within a multi-council catalog."""
    server_config = _extract_server_section(raw_catalog, where="catalog-level")

    shared = raw_catalog.get("shared", {})
    if shared is None:
        shared = {}
    if not isinstance(shared, dict):
        raise ValueError("'shared' must be a mapping when provided")
    normalized_shared = copy.deepcopy(shared)
    _normalize_server_section_in_place(normalized_shared, where="shared")

    candidate = copy.deepcopy(profile)
    candidate_has_null_server = any(
        k in candidate and candidate[k] is None for k in _SERVER_CONFIG_KEYS
    )
    candidate_server = _normalize_server_section_in_place(
        candidate, where=f"council {council_id!r}"
    )
    clear_server_from_shared = candidate_server is None and candidate_has_null_server
    if entry_overrides:
        overrides = copy.deepcopy(entry_overrides)
        overrides_has_null_server = any(
            k in overrides and overrides[k] is None for k in _SERVER_CONFIG_KEYS
        )
        override_server = _normalize_server_section_in_place(
            overrides, where=f"council {council_id!r}"
        )
        if override_server is None and overrides_has_null_server:
            candidate.pop("server", None)
            clear_server_from_shared = True
        elif override_server is not None:
            clear_server_from_shared = False
        candidate = _deep_merge(candidate, overrides)

    candidate = _normalize_catalog_council_runtime(candidate, server_config=server_config)
    if clear_server_from_shared and server_config is None:
        normalized_shared.pop("server", None)
    resolved = _deep_merge(normalized_shared, candidate)
    resolved["council_id"] = resolved.get("council_id") or council_id
    if resolved["council_id"] != council_id:
        raise ValueError(
            f"council map key {council_id!r} does not match council_id {resolved['council_id']!r}"
        )
    settings = CouncilSettings.model_validate(resolved)
    if run_preflight:
        validate_council_deployment_preflight(settings)
    return settings


def load_council_catalog(path: str) -> CouncilCatalogSettings:
    """Load one or more council definitions from YAML.

    Backward-compatible single-council files are normalized to a catalog
    containing one council. Multi-council files use:

    ```yaml
    default_council_id: council-prod
    shared:
      redis: ...
      llm_backends: ...
    councils:
      council-prod:
        members: [...]
      council-infra:
        members: [...]
    ```

    A council can inherit a whole file with ``config_file`` and override
    fields of it. Mappings merge; lists are replaced. ``member_overrides``
    changes inherited members by ``id`` without restating the list:

    ```yaml
    councils:
      council-chat-agent:
        config_file: ../../council.yaml
        council_id: council-chat-agent
        member_overrides:
          - id: command-integrity
            evaluation_criteria:
              task_support: "..."
    ```
    """
    return resolve_council_catalog(load_council_yaml_mapping(path), Path(path).resolve().parent)


def resolve_council_catalog(
    raw: dict[str, Any],
    base_dir: Path,
    *,
    run_preflight: bool = True,
) -> CouncilCatalogSettings:
    """Validate and resolve catalog data and its relative profile references."""
    if "councils" not in raw:
        if "member_overrides" in raw:
            # CouncilSettings would silently drop the key.
            raise ValueError("member_overrides requires a councils entry with config_file")
        settings = CouncilSettings.model_validate(raw)
        if run_preflight:
            validate_council_deployment_preflight(settings)
        return CouncilCatalogSettings(
            default_council_id=settings.council_id,
            councils={settings.council_id: settings},
        )

    _extract_server_section(raw, where="catalog-level")

    councils_raw = raw.get("councils")
    if not isinstance(councils_raw, dict) or not councils_raw:
        raise ValueError("multi-council config requires a non-empty 'councils' mapping")

    shared = raw.get("shared", {})
    if shared is None:
        shared = {}
    if not isinstance(shared, dict):
        raise ValueError("'shared' must be a mapping when provided")

    councils: dict[str, CouncilSettings] = {}
    for council_id, council_raw in councils_raw.items():
        if not isinstance(council_id, str) or not council_id:
            raise ValueError("council ids must be non-empty strings")
        if council_raw is None:
            council_raw = {}
        if not isinstance(council_raw, dict):
            raise ValueError(f"council {council_id!r} must be a mapping")
        config_ref = council_raw.get("config_file")
        if config_ref:
            if not isinstance(config_ref, str):
                raise ValueError(f"council {council_id!r} config_file must be a string")
            ref_path = Path(config_ref)
            if not ref_path.is_absolute():
                ref_path = base_dir / ref_path
            referenced = load_council_yaml_mapping(ref_path)
            validate_referenced_profile(council_id, config_ref, referenced)
            overrides = {key: value for key, value in council_raw.items() if key != "config_file"}
            if "member_overrides" in overrides:
                if "members" in overrides:
                    raise ValueError(
                        f"council {council_id!r} cannot combine members with member_overrides"
                    )
                overrides["members"] = _override_members_by_id(
                    council_id, referenced.get("members"), overrides.pop("member_overrides")
                )
            settings = resolve_catalog_council_settings(
                raw,
                council_id,
                referenced,
                entry_overrides=overrides,
                run_preflight=run_preflight,
            )
        else:
            if "member_overrides" in council_raw:
                raise ValueError(f"council {council_id!r} member_overrides requires config_file")
            settings = resolve_catalog_council_settings(
                raw, council_id, council_raw, run_preflight=run_preflight
            )
        councils[council_id] = settings

    default_id = raw.get("default_council_id") or next(iter(councils))
    if default_id not in councils:
        raise ValueError(
            f"default_council_id {default_id!r} is not defined in councils: {sorted(councils)}"
        )
    return CouncilCatalogSettings(default_council_id=default_id, councils=councils)


def load_config(path: str) -> CouncilSettings:
    """
    Load council configuration from a YAML file.

    The YAML structure mirrors the CouncilSettings model:

    ```yaml
    council_id: "my-council"
    require_justification: true

    llm_backends:
      nim-main:
        provider: nim
        model: nvidia/nemotron-3-ultra-550b-a55b
        api_key: "${NVIDIA_API_KEY}"
        base_url: "https://integrate.api.nvidia.com/v1"
        max_tokens: 8192

    members:
      - id: security-reviewer
        backend: nim-main
        weight: 1
        priorities:
          - "Evaluate security implications and privilege escalation risks"
          - "Verify blast radius is accurately described"

    nat:
      host: "0.0.0.0"
      port: 9901
    ```
    """
    return load_council_catalog(path).get()
