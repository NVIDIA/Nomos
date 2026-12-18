# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Request-local facts for Council model calls, independent of transport and telemetry."""

import asyncio
from collections.abc import Awaitable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .base import LLMResponse, token_count


class ModelUsage(BaseModel):
    """Known counts across Council backend attempts, including rejected responses."""

    model_config = ConfigDict(frozen=True)

    backend_attempts: int
    retries: int
    fallback_attempts: int
    known_input_tokens: int
    known_output_tokens: int
    missing_usage_attempts: int
    unresolved_admissions: int
    sdk_retries_possible: bool
    complete: bool
    total_tokens: int | None


@dataclass(frozen=True)
class Attempt:
    invocation_id: str
    ordinal: int
    role: str
    member_id: str | None = None
    requested_backend: str | None = None
    backend_id: str | None = None
    route: Literal["primary", "retry", "fallback"] = "primary"


@dataclass(frozen=True)
class CallFact:
    attempt: Attempt
    kind: Literal[
        "admitted",
        "not_started",
        "responded",
        "failed",
        "cancelled",
        "accepted",
        "invalid_response",
    ]
    input_tokens: int | None = None
    output_tokens: int | None = None
    sdk_max_retries: int | None = None


# Tasks in a request share a collector. Each task passes its own immutable attempt
# explicitly so a parallel member cannot overwrite another member's identity.
_facts: ContextVar[list[CallFact] | None] = ContextVar("council_calls", default=None)


@contextmanager
def collect_calls() -> Iterator[list[CallFact]]:
    facts: list[CallFact] = []
    token = _facts.set(facts)
    try:
        yield facts
    finally:
        _facts.reset(token)


def record(fact: CallFact) -> None:
    facts = _facts.get()
    if facts is not None:
        facts.append(fact)


async def observe_completion(
    attempt: Attempt | None, completion: Awaitable[LLMResponse], sdk_max_retries: int | None = None
) -> LLMResponse:
    """Observe the inner backend once, after any wait for capacity."""
    if attempt is None or _facts.get() is None:
        return await completion
    record(CallFact(attempt, "admitted"))
    try:
        response = await completion
    except (Exception, asyncio.CancelledError) as exc:
        kind: Literal["cancelled", "failed"] = (
            "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        )
        # Do not retain exception messages, provider payloads or tracebacks.
        record(_outcome(attempt, kind, exc, sdk_max_retries))
        raise
    record(_outcome(attempt, "responded", response, sdk_max_retries))
    return response


def _outcome(
    attempt: Attempt,
    kind: Literal["responded", "cancelled", "failed"],
    source: object,
    sdk_max_retries: int | None,
) -> CallFact:
    try:
        usage = getattr(source, "usage", None)
    except Exception:
        usage = None
    counts = usage if type(usage) is dict else {}
    return CallFact(
        attempt,
        kind,
        token_count(counts.get("input_tokens", counts.get("prompt_tokens"))),
        token_count(counts.get("output_tokens", counts.get("completion_tokens"))),
        sdk_max_retries,
    )


@contextmanager
def parsing(attempt: Attempt) -> Iterator[None]:
    try:
        yield
    except Exception:
        record(CallFact(attempt, "invalid_response"))
        raise
    record(CallFact(attempt, "accepted"))


def summarize(facts: Iterable[CallFact]) -> ModelUsage:
    """Only backend outcomes carry spend. A parse result never adds another call."""
    admitted: set[Attempt] = set()
    settled: set[Attempt] = set()
    attempts = retries = fallbacks = inputs = outputs = missing = 0
    sdk_uncertain = False
    for fact in facts:
        attempt = fact.attempt
        if fact.kind == "admitted":
            admitted.add(attempt)
        elif fact.kind == "not_started":
            settled.add(attempt)
        elif fact.kind in ("responded", "failed", "cancelled") and attempt not in settled:
            settled.add(attempt)
            attempts += 1
            retries += attempt.route == "retry"
            fallbacks += attempt.route == "fallback"
            inputs += fact.input_tokens or 0
            outputs += fact.output_tokens or 0
            missing += fact.input_tokens is None or fact.output_tokens is None
            sdk_uncertain |= fact.sdk_max_retries != 0
    unresolved = len(admitted - settled)
    complete = not (missing or unresolved or sdk_uncertain)
    return ModelUsage(
        backend_attempts=attempts,
        retries=retries,
        fallback_attempts=fallbacks,
        known_input_tokens=inputs,
        known_output_tokens=outputs,
        missing_usage_attempts=missing,
        unresolved_admissions=unresolved,
        sdk_retries_possible=sdk_uncertain,
        complete=complete,
        total_tokens=inputs + outputs if complete else None,
    )
