# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the single-turn image's source patch without installing the sidecar SDK."""

import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy.guardrails import configure_screening as patch

# Minimal source fixture retaining the pinned SDK's cache-write block and indentation.
_SDK_SOURCE = """class Rails:
    def __init__(self):
        self.events_history_cache = {}

    def screen(self, messages, new_message, state=None):
        events = [*messages, new_message]
        output_state = None
        if events:
            # If a state object is not used, then we use the implicit caching
            if state is None:
                # Save the new events in the history and update the cache
                cache_key = get_history_cache_key((messages) + [new_message])  # type: ignore
                self.events_history_cache[cache_key] = events
            else:
                output_state = {"events": events}
        return output_state


get_history_cache_key = tuple
"""


def install_source(tmp_path, monkeypatch, body, version="0.24.0") -> Path:
    source = tmp_path / "nemoguardrails/rails/llm/llmrails.py"
    source.parent.mkdir(parents=True)
    source.write_text(body, encoding="utf-8")
    server = tmp_path / "nemoguardrails/server/api.py"
    server.parent.mkdir()
    server.write_text(_SERVER_SOURCE, encoding="utf-8")
    sdk = SimpleNamespace(version=version, locate_file=lambda name: tmp_path / name)
    monkeypatch.setattr(patch, "distribution", lambda name: {"nemoguardrails": sdk}[name])
    return source


def test_independent_screens_stay_stateless_and_explicit_state_survives(tmp_path, monkeypatch):
    source = install_source(tmp_path, monkeypatch, _SDK_SOURCE)
    patch.configure_screening()
    spec = spec_from_file_location("patched_llmrails", source)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    rails = module.Rails()

    for idx in range(12):
        assert rails.screen(["hello"], str(idx)) is None
    assert rails.screen(["hello"], "reply", state={}) == {"events": ["hello", "reply"]}
    assert rails.events_history_cache == {}


@pytest.mark.parametrize(
    ("version", "body", "error"),
    [
        ("0.25.0", _SDK_SOURCE, "SDK version"),
        ("0.24.0", _SDK_SOURCE.replace("if state is None:", "if not state:"), "implementation"),
        ("0.24.0", _SDK_SOURCE * 2, "implementation"),
    ],
)
def test_rejected_patch_preserves_source(tmp_path, monkeypatch, version, body, error):
    source = install_source(tmp_path, monkeypatch, body, version)
    with pytest.raises(SystemExit, match=error):
        patch.configure_screening()
    assert source.read_text(encoding="utf-8") == body


_SERVER_SOURCE = """import logging

logging.basicConfig(level=logging.INFO)

def LLMRails(config, verbose):
    if verbose:
        print(config)
    logging.info("input %s", config)
    logging.exception("failure %s", config)
    return "screened"

def screen(full_llm_rails_config):
    llm_rails = LLMRails(config=full_llm_rails_config, verbose=True)
    return llm_rails

print(screen("synthetic-canary"))
"""


def test_server_keeps_prose_out_of_output(tmp_path, monkeypatch):
    install_source(tmp_path, monkeypatch, _SDK_SOURCE)
    server = tmp_path / "nemoguardrails/server/api.py"
    patch.configure_screening()
    result = subprocess.run([sys.executable, str(server)], check=True, capture_output=True)
    assert result.stdout == b"screened\n"
    assert b"synthetic-canary" not in result.stderr


@pytest.mark.parametrize("changed", ["logging.basicConfig", "verbose=True"])
def test_server_patch_rejects_sdk_drift(tmp_path, monkeypatch, changed):
    source = install_source(tmp_path, monkeypatch, _SDK_SOURCE)
    server = tmp_path / "nemoguardrails/server/api.py"
    server.write_text(_SERVER_SOURCE.replace(changed, "changed"), encoding="utf-8")
    with pytest.raises(SystemExit, match="logging"):
        patch.configure_screening()
    assert source.read_text(encoding="utf-8") == _SDK_SOURCE
