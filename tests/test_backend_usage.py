# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Provider adapters retain the reported parts of token usage independently."""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from nomos.llm.anthropic_backend import AnthropicBackend
from nomos.llm.nim_backend import NIMBackend
from nomos.llm.nv_inference_backend import NVInferenceBackend
from nomos.llm.openai_backend import OpenAIBackend


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", [OpenAIBackend, NIMBackend, NVInferenceBackend])
@pytest.mark.parametrize(
    "usage,expected",
    [
        (None, {}),
        ({"prompt_tokens": 0}, {"prompt_tokens": 0}),
        ({"total_tokens": 8}, {"total_tokens": 8}),
        ({"prompt_tokens": None, "completion_tokens": 7}, {"completion_tokens": 7}),
        ({"prompt_tokens": 2**53 + 1, "completion_tokens": 10**309}, {}),
        ({"prompt_tokens": False, "completion_tokens": -1}, {}),
        ({"prompt_tokens": "0", "completion_tokens": 1.5}, {}),
    ],
)
async def test_openai_style_usage(monkeypatch, backend, usage, expected):
    choice = SimpleNamespace(message=SimpleNamespace(content="{}"), finish_reason="stop")
    response = SimpleNamespace(id="offline", model="model", choices=[choice])
    if usage is not None:
        response.usage = SimpleNamespace(**usage)
    client = Mock()
    client.chat.completions.create = AsyncMock(return_value=response)
    sdk = SimpleNamespace(AsyncOpenAI=Mock(return_value=client))
    monkeypatch.setitem(sys.modules, "openai", sdk)

    result = await backend(api_key="").complete([])

    client.chat.completions.create.assert_awaited_once()
    assert result.content == "{}"
    assert result.usage == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage,expected",
    [
        (None, {}),
        ({"output_tokens": 0}, {"output_tokens": 0}),
        ({"input_tokens": 3, "output_tokens": None}, {"input_tokens": 3}),
        ({"input_tokens": -1, "output_tokens": True}, {}),
    ],
)
async def test_anthropic_usage(monkeypatch, usage, expected):
    response = SimpleNamespace(
        id="offline",
        model="model",
        content=[SimpleNamespace(text="{}")],
        stop_reason="end_turn",
        usage=SimpleNamespace(**usage) if usage is not None else None,
    )
    client = Mock()
    client.messages.create = AsyncMock(return_value=response)
    sdk = SimpleNamespace(AsyncAnthropic=Mock(return_value=client))
    monkeypatch.setitem(sys.modules, "anthropic", sdk)

    result = await AnthropicBackend(api_key="").complete([])

    client.messages.create.assert_awaited_once()
    assert result.content == "{}"
    assert result.usage == expected
