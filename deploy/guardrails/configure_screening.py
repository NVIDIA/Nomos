# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep independent screens out of the pinned server's history and runtime logs."""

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


_SERVER_LOGGING = "logging.basicConfig(level=logging.INFO)"
_VERBOSE_RAILS = "LLMRails(config=full_llm_rails_config, verbose=True)"


def configure_screening() -> None:
    sdk = distribution("nemoguardrails")
    if sdk.version != "0.24.0":
        raise SystemExit("Review the Guardrails screening patches for this SDK version")
    source = sdk.locate_file("nemoguardrails/rails/llm/llmrails.py")
    code = source.read_text(encoding="utf-8")
    if code.count(_IMPLICIT_HISTORY) != 1:
        raise SystemExit("Pinned NeMo Guardrails conversation cache implementation changed")
    server = sdk.locate_file("nemoguardrails/server/api.py")
    api = server.read_text(encoding="utf-8")
    if api.count(_SERVER_LOGGING) != 1 or api.count(_VERBOSE_RAILS) != 1:
        raise SystemExit("Pinned NeMo Guardrails server logging implementation changed")

    # This process only serves screening requests. Even with tracing off, SDK
    # events and exceptions can include prose. The structured rail evidence
    # returned in the HTTP response is independent of Python logging.
    api = api.replace(_SERVER_LOGGING, "logging.disable(logging.CRITICAL)")
    api = api.replace(_VERBOSE_RAILS, "LLMRails(config=full_llm_rails_config, verbose=False)")
    server.write_text(api, encoding="utf-8")
    source.write_text(code.replace(_IMPLICIT_HISTORY, _EXPLICIT_HISTORY), encoding="utf-8")


if __name__ == "__main__":
    configure_screening()
