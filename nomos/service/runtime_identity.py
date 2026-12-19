# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Identity of the Python code and authorization configuration loaded by a Council."""

from __future__ import annotations

import hashlib
import json
import os
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

from nomos.level_0.types.tool_definition import TrustedToolDefinition

if TYPE_CHECKING:
    from nomos.config.settings import CouncilSettings


class RuntimeIdentity(BaseModel):
    """Non-secret identity scoped to a loaded Council service."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    council_id: str
    source_digest: str
    configuration_digest: str


def _digest(value: dict[str, Any]) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _source_digest(root: Path) -> str:
    def raise_walk_error(error: OSError) -> None:
        raise error

    hashes = {}
    for package in ("nomos", "nomos_runtime", "trusted_executor_contract"):
        try:
            for directory, _, files in os.walk(root / package, onerror=raise_walk_error):
                for name in files:
                    if name.endswith(".py"):
                        path = Path(directory) / name
                        hashes[path.relative_to(root).as_posix()] = hashlib.sha256(
                            path.read_bytes()
                        ).hexdigest()
        except OSError as exc:
            raise RuntimeError(f"Cannot fingerprint Python package {package}") from exc
        if f"{package}/__init__.py" not in hashes:
            raise RuntimeError(f"Incomplete Python package {package}")
    return _digest(hashes)


@cache
def source_digest() -> str:
    # Both the source tree and the wheel install these packages as siblings.
    return _source_digest(Path(__file__).resolve().parents[2])


def _endpoint(url: str) -> tuple[str, str | None, int | None, str]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port, parts.path


def runtime_identity(settings: CouncilSettings) -> RuntimeIdentity:
    """Fingerprint the authorization profile without credentials or raw connection URLs."""
    configuration = settings.model_dump(
        mode="json",
        include={
            "council_id",
            "members",
            "chairman",
            "code_review",
            "llm_fallbacks",
            "llm_max_retries",
            "llm_retry_budget_seconds",
            "llm_max_retry_after_seconds",
            "require_auth",
            "require_council_membership",
            "allow_uncertified_evidence",
            "require_justification",
            "default_token_ttl_seconds",
        },
    )
    configuration["tools"] = (
        None
        if settings.tools is None
        else [
            TrustedToolDefinition.model_validate(tool).to_public_dict() for tool in settings.tools
        ]
    )
    configuration["member_prompts"] = [
        hashlib.sha256(member.build_system_prompt().encode()).hexdigest()
        for member in settings.members
    ]
    policy_controls = settings.model_dump(
        mode="json",
        include={
            "storage": {"mode", "host_approval_claims", "host_approval_request_ttl_seconds"},
            "guardrails": {
                "enabled",
                "url",
                "config_id",
                "timeout_ms",
                "fail_closed",
                "mode",
                "channels",
                "max_input_bytes",
                "max_response_bytes",
                "max_in_flight",
            },
        },
    )
    if "guardrails" in policy_controls:
        guardrails = policy_controls["guardrails"]
        guardrails["endpoint"] = _endpoint(guardrails.pop("url"))
    configuration.update(policy_controls)
    configuration["llm_backends"] = {
        name: {
            **cfg.model_dump(mode="json", exclude={"api_key", "base_url"}),
            "endpoint": _endpoint(cfg.base_url),
        }
        for name, cfg in settings.llm_backends.items()
    }
    configuration["opa"] = {
        **settings.opa.model_dump(mode="json", exclude={"url"}),
        "endpoint": _endpoint(settings.opa.url),
    }
    configuration["system_one"] = {
        **settings.system_one.model_dump(mode="json", exclude={"api_key", "base_url"}),
        "endpoint": _endpoint(settings.system_one.base_url),
    }
    return RuntimeIdentity(
        council_id=settings.council_id,
        source_digest=source_digest(),
        configuration_digest=_digest(configuration),
    )
