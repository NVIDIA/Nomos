# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline checks at the Council retry and backend admission boundaries."""

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from nomos.config.settings import CouncilMemberConfig
from nomos.level_0.types import Intent
from nomos.level_0.types.packaged_file import PackagedFile
from nomos.llm.anthropic_backend import AnthropicBackend
from nomos.llm.base import LLMCallCandidate, LLMResponse, LLMTimeoutError
from nomos.llm.call_accounting import Attempt, CallFact, collect_calls, summarize
from nomos.llm.council_agent import (
    CodeReviewAgent,
    CouncilMemberAgent,
    _complete_with_retry,
    _RetryExhaustedError,
)
from nomos.llm.limiter import EndpointLimiter, LimitedBackend
from nomos.llm.nim_backend import NIMBackend
from nomos.llm.nv_inference_backend import NVInferenceBackend
from nomos.llm.openai_backend import OpenAIBackend


def backend(*outcomes, sdk_max_retries=0):
    inner = AsyncMock()
    inner.complete.side_effect = outcomes
    return LimitedBackend(inner, EndpointLimiter(1), sdk_max_retries=sdk_max_retries)


def run(primary, backup=None):
    candidates = None
    if backup:
        candidates = tuple(
            LLMCallCandidate(name, "mock", name, 5, model)
            for name, model in (("primary", primary), ("backup", backup))
        )
    return _complete_with_retry(
        primary,
        [],
        temperature=0,
        max_tokens=16,
        parse=json.loads,
        log_ctx="test",
        call_candidates=candidates,
        max_retries=1,
    )


def test_unresolved_admission_is_not_a_dispatch():
    attempt = Attempt("a", 1, "chairman")
    admitted = CallFact(attempt, "admitted")
    usage = summarize([admitted])
    assert usage.backend_attempts == 0 and usage.unresolved_admissions == 1
    assert not usage.complete and usage.total_tokens is None
    skipped = summarize([admitted, CallFact(attempt, "not_started")])
    assert skipped.complete and skipped.total_tokens == skipped.backend_attempts == 0


@pytest.mark.asyncio
async def test_parse_retry_counts_each_response_once(monkeypatch):
    monkeypatch.setattr("nomos.llm.council_agent.RETRY_DELAY_SECONDS", 0)
    model = backend(
        LLMResponse(content="bad", usage={"input_tokens": 2, "output_tokens": 0}),
        LLMResponse(content="{}", usage={"prompt_tokens": 3, "completion_tokens": 7}),
    )
    with collect_calls() as facts:
        await run(model)
    assert [f.kind for f in facts] == [
        "admitted",
        "responded",
        "invalid_response",
        "admitted",
        "responded",
        "accepted",
    ]
    assert len({f.attempt.invocation_id for f in facts}) == 1
    usage = summarize(facts)
    assert usage.complete and usage.total_tokens == 12
    assert usage.backend_attempts == 2 and usage.retries == 1 and usage.fallback_attempts == 0


@pytest.mark.asyncio
async def test_timeout_and_approved_fallback():
    first = backend(LLMTimeoutError())
    second = backend(LLMResponse(content="{}", usage={"input_tokens": 850, "output_tokens": 96}))
    with collect_calls() as facts:
        await run(first, second)
    assert summarize(facts).model_dump() == {
        "backend_attempts": 2,
        "retries": 0,
        "fallback_attempts": 1,
        "known_input_tokens": 850,
        "known_output_tokens": 96,
        "missing_usage_attempts": 1,
        "unresolved_admissions": 0,
        "sdk_retries_possible": False,
        "complete": False,
        "total_tokens": None,
    }


@pytest.mark.asyncio
async def test_invalid_approved_response_is_terminal_and_keeps_partial_usage():
    model = backend(LLMResponse(content="bad", usage={"completion_tokens": 9}))
    with collect_calls() as facts, pytest.raises(_RetryExhaustedError):
        await run(model, backend())
    assert [f.kind for f in facts] == ["admitted", "responded", "invalid_response"]
    usage = summarize(facts)
    assert usage.known_output_tokens == 9 and usage.missing_usage_attempts == 1
    assert not usage.complete and usage.total_tokens is None


@pytest.mark.asyncio
@pytest.mark.parametrize("sdk", [None, 2, 0])
async def test_sdk_uncertainty_and_explicit_zero(sdk):
    model = backend(
        LLMResponse(content="{}", usage={"input_tokens": 0, "output_tokens": 0}),
        sdk_max_retries=sdk,
    )
    with collect_calls() as facts:
        await run(model)
    usage = summarize(facts)
    assert usage.sdk_retries_possible == (sdk != 0)
    assert usage.complete == (sdk == 0)
    assert usage.total_tokens == (0 if sdk == 0 else None)
    assert usage.missing_usage_attempts == 0


@pytest.mark.asyncio
async def test_cancellation_before_and_after_entry():
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    model = backend()
    model._inner.complete.side_effect = blocked
    with collect_calls() as facts:
        first = asyncio.create_task(run(model))
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(run(model))
        async with asyncio.timeout(2):
            while not model.limiter.waiting:
                await asyncio.sleep(0)
        for task in (second, first):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert [f.kind for f in facts] == ["admitted", "not_started", "cancelled"]
    usage = summarize(facts)
    assert usage.backend_attempts == usage.missing_usage_attempts == 1
    assert not usage.complete and usage.unresolved_admissions == 0


@pytest.mark.asyncio
async def test_debate_and_packaged_review_are_distinct_invocations():
    intent = Intent(
        intent_id="intent-roles",
        agent_id="reader",
        action_type="file.read",
        description="Read status",
        target_resource="/workspace/status",
        packaged_files=[PackagedFile(path="status.py", content_base64="cHJpbnQoMSkK")],
    )
    response = LLMResponse(content="malformed", usage={"input_tokens": 7, "output_tokens": 3})
    model = backend(response, response)
    model._inner.provider_name = Mock(return_value="mock")
    member = CouncilMemberAgent(
        CouncilMemberConfig(id="member", backend="primary"), model, max_retries=0
    )
    with collect_calls() as facts:
        await member.debate_evaluate(intent, "debate")
        await CodeReviewAgent(model, max_retries=0).review_intent_files(intent)
    assert {f.attempt.role for f in facts} == {"debate", "code_review"}
    assert len({f.attempt.invocation_id for f in facts}) == 2
    assert summarize(facts).total_tokens == 20


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter", [OpenAIBackend, NVInferenceBackend, NIMBackend, AnthropicBackend]
)
async def test_usage_survives_malformed_sdk_envelope(adapter, monkeypatch):
    class SDKError(Exception):
        """Stand-in for SDK exception types inspected by the fallback classifier."""

    sdk = SimpleNamespace(
        APIStatusError=SDKError, APITimeoutError=SDKError, APIConnectionError=SDKError
    )
    client = Mock()
    if adapter is AnthropicBackend:
        reply = SimpleNamespace(
            usage=SimpleNamespace(input_tokens=13, output_tokens=7), content=None
        )
        client.messages.create = AsyncMock(return_value=reply)
        sdk.AsyncAnthropic = Mock(return_value=client)
        monkeypatch.setitem(sys.modules, "anthropic", sdk)
    else:
        reply = SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=13, completion_tokens=7), choices=[]
        )
        client.chat.completions.create = AsyncMock(return_value=reply)
        sdk.AsyncOpenAI = Mock(return_value=client)
        monkeypatch.setitem(sys.modules, "openai", sdk)
    inner = adapter(api_key="")
    model = LimitedBackend(inner, EndpointLimiter(1), sdk_max_retries=0)
    with collect_calls() as facts, pytest.raises(_RetryExhaustedError):
        await run(model, backend())
    usage = summarize(facts)
    assert usage.backend_attempts == 1
    assert usage.total_tokens == 20


@pytest.mark.asyncio
async def test_bad_failure_metadata_cannot_prevent_approved_fallback():
    class BadUsage(dict):
        def get(self, key, default=None):
            raise ValueError("unavailable")

    error = LLMTimeoutError()
    error.usage = BadUsage()
    second = backend(LLMResponse(content="{}", usage={"input_tokens": 8, "output_tokens": 1}))
    with collect_calls() as facts:
        await run(backend(error), second)
    usage = summarize(facts)
    assert usage.backend_attempts == 2 and usage.missing_usage_attempts == 1
    assert usage.known_input_tokens == 8 and usage.total_tokens is None


@pytest.mark.asyncio
async def test_transport_safe_totals_across_retries(monkeypatch):
    monkeypatch.setattr("nomos.llm.council_agent.RETRY_DELAY_SECONDS", 0)
    limit = 2**31 - 1
    counts = {"input_tokens": limit, "output_tokens": limit}
    model = backend(
        LLMResponse(content="bad", usage=counts), LLMResponse(content="{}", usage=counts)
    )
    with collect_calls() as facts:
        await run(model)
    usage = summarize(facts)
    assert usage.complete and usage.total_tokens == 4 * limit
    assert float(usage.total_tokens) == usage.total_tokens
