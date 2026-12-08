# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Disable implicit multi-turn history in the pinned, single-turn screening image."""

from importlib.metadata import distribution

_IMPLICIT_HISTORY = """            # If a state object is not used, then we use the implicit caching
            if state is None:
                # Save the new events in the history and update the cache
                cache_key = get_history_cache_key((messages) + [new_message])  # type: ignore
                self.events_history_cache[cache_key] = events
            else:
                output_state = {"events": events}
"""
_EXPLICIT_HISTORY = """            if state is not None:
                output_state = {"events": events}
"""


def disable_conversation_cache() -> None:
    sdk = distribution("nemoguardrails")
    if sdk.version != "0.24.0":
        raise SystemExit("Review the Guardrails conversation cache patch for this SDK version")
    source = sdk.locate_file("nemoguardrails/rails/llm/llmrails.py")
    code = source.read_text(encoding="utf-8")
    if code.count(_IMPLICIT_HISTORY) != 1:
        raise SystemExit("Pinned NeMo Guardrails conversation cache implementation changed")
    source.write_text(code.replace(_IMPLICIT_HISTORY, _EXPLICIT_HISTORY), encoding="utf-8")


if __name__ == "__main__":
    disable_conversation_cache()
