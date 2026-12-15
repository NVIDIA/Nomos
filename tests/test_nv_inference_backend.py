# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the NVIDIA inference LLM backend."""

from __future__ import annotations

import json
import sys
import types
from functools import partial
from types import SimpleNamespace

import httpx
import pytest

from nomos.llm.base import LLMMessage, LLMRole
from nomos.llm.nv_inference_backend import NVInferenceBackend


class _FakeCompletions:
    def __init__(self):
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            id="chatcmpl-test",
            model=kwargs["model"],
            choices=[SimpleNamespace(message=SimpleNamespace(content="{}"), finish_reason="stop")],
            usage=None,
        )


class _FakeOpenAIClient:
    last_client: _FakeOpenAIClient | None = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.chat = SimpleNamespace(completions=_FakeCompletions())
        _FakeOpenAIClient.last_client = self


@pytest.fixture
def fake_openai(monkeypatch):
    module = types.ModuleType("openai")
    module.AsyncOpenAI = _FakeOpenAIClient
    monkeypatch.setitem(sys.modules, "openai", module)
    _FakeOpenAIClient.last_client = None
    return _FakeOpenAIClient


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "aws/anthropic/bedrock-claude-opus-4-7",
        "azure/anthropic/claude-sonnet-5",
        "openai/openai/gpt-5.5",
        "openai/openai/gpt-5.6-terra",
    ],
)
async def test_nv_inference_omits_temperature_for_models_that_reject_it(fake_openai, model):
    backend = NVInferenceBackend(api_key="test", model=model)

    await backend.complete(
        [LLMMessage(role=LLMRole.USER, content="hello")],
        temperature=0.0,
        max_tokens=1024,
    )

    client = fake_openai.last_client
    assert client is not None
    call = client.chat.completions.calls[0]
    assert call["model"] == model
    assert "temperature" not in call


@pytest.mark.asyncio
async def test_nv_inference_uses_max_completion_tokens_for_terra(fake_openai):
    backend = NVInferenceBackend(api_key="test", model="openai/openai/gpt-5.6-terra")

    await backend.complete(
        [LLMMessage(role=LLMRole.USER, content="hello")],
        max_tokens=1024,
    )

    client = fake_openai.last_client
    assert client is not None
    call = client.chat.completions.calls[0]
    assert call["max_completion_tokens"] == 1024
    assert "max_tokens" not in call


@pytest.mark.asyncio
async def test_nv_inference_sends_temperature_for_other_models(fake_openai):
    backend = NVInferenceBackend(api_key="test", model="azure/openai/gpt-5.4")

    await backend.complete(
        [LLMMessage(role=LLMRole.USER, content="hello")],
        temperature=0.0,
        max_tokens=1024,
    )

    client = fake_openai.last_client
    assert client is not None
    call = client.chat.completions.calls[0]
    assert call["model"] == "azure/openai/gpt-5.4"
    assert call["temperature"] == 0.0
    assert call["max_tokens"] == 1024
    assert "max_completion_tokens" not in call


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "token_field", "sampling"),
    [
        ("openai/openai/gpt-6.1-sol", "max_completion_tokens", {}),
        ("gcp/google/gemini-4-argon", "max_tokens", {}),
        ("azure/anthropic/claude-opus-4-8", "max_tokens", {}),
        ("azure/openai/gpt-5.4", "max_tokens", {"temperature": 0.7, "top_p": 0.9}),
    ],
)
async def test_nv_inference_serializes_model_request_fields(
    monkeypatch, model, token_field, sampling
):
    openai = pytest.importorskip("openai")
    requests = []

    def capture_request(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "model": model,
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(capture_request)) as client:
        monkeypatch.setattr(openai, "AsyncOpenAI", partial(openai.AsyncOpenAI, http_client=client))
        backend = NVInferenceBackend(api_key="test", model=model, top_p=0.9)
        await backend.complete(
            [LLMMessage(role=LLMRole.USER, content="Return JSON.")],
            temperature=0.7,
            max_tokens=123,
            response_format={"type": "json_object"},
        )

    assert requests == [
        {
            "model": model,
            "messages": [{"role": "user", "content": "Return JSON."}],
            token_field: 123,
            "response_format": {"type": "json_object"},
            **sampling,
        }
    ]


@pytest.mark.asyncio
async def test_nv_inference_omits_response_format_for_models_that_reject_it(fake_openai):
    backend = NVInferenceBackend(api_key="test", model="openai/openai/gpt-5.6-terra")

    await backend.complete(
        [LLMMessage(role=LLMRole.USER, content="hello")],
        response_format={"type": "json_object"},
    )

    client = fake_openai.last_client
    assert client is not None
    call = client.chat.completions.calls[0]
    assert call["model"] == "openai/openai/gpt-5.6-terra"
    assert "response_format" not in call


@pytest.mark.asyncio
async def test_nv_inference_sends_response_format_for_other_models(fake_openai):
    backend = NVInferenceBackend(api_key="test", model="gcp/google/gemini-3.8-flash")

    await backend.complete(
        [LLMMessage(role=LLMRole.USER, content="hello")],
        response_format={"type": "json_object"},
    )

    client = fake_openai.last_client
    assert client is not None
    call = client.chat.completions.calls[0]
    assert call["model"] == "gcp/google/gemini-3.8-flash"
    assert call["response_format"] == {"type": "json_object"}


def test_nv_inference_uses_versioned_default_url(fake_openai):
    NVInferenceBackend(api_key="test")  # pragma: allowlist secret

    client = fake_openai.last_client
    assert client is not None
    assert client.kwargs["base_url"] == "https://inference-api.nvidia.com/v1"


def test_nv_inference_passes_timeout_and_retries_to_client(fake_openai):
    NVInferenceBackend(api_key="test", timeout=30.0, max_retries=0)  # pragma: allowlist secret

    client = fake_openai.last_client
    assert client is not None
    assert client.kwargs["timeout"] == 30.0
    assert client.kwargs["max_retries"] == 0


def test_nv_inference_omits_timeout_kwargs_when_unset(fake_openai):
    NVInferenceBackend(api_key="test")  # pragma: allowlist secret

    client = fake_openai.last_client
    assert client is not None
    assert "timeout" not in client.kwargs
    assert "max_retries" not in client.kwargs
