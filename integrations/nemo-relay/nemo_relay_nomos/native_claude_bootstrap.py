# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared configuration for starting Claude before its first tool offer is available."""

from __future__ import annotations

import re

from .native_contracts import valid_guarded_tool_names


def claude_hook_matcher(guarded_tool_names: tuple[str, ...] | None) -> str:
    """Use Claude's regex matcher for exact tool names, or match its entire inventory."""
    if guarded_tool_names is None:
        return ".*"
    if not valid_guarded_tool_names(guarded_tool_names):
        raise ValueError("invalid exact Claude tool names")
    return "^(" + "|".join(re.escape(name) for name in sorted(guarded_tool_names)) + ")$"


def claude_hook_settings(
    hook_command: tuple[str, ...],
    timeout: float,
    guarded_tool_names: tuple[str, ...] | None = None,
    *,
    prompt_capture: bool = False,
) -> dict:
    """Register native lifecycle hooks without changing Claude's permissions or tool inventory."""
    return {
        "hooks": {
            event: [
                {
                    **(
                        {"matcher": claude_hook_matcher(guarded_tool_names)}
                        if event not in ("PostToolBatch", "UserPromptSubmit")
                        else {}
                    ),
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command[0],
                            "args": [*hook_command[1:], verb],
                            "timeout": timeout,
                            "onFailure": "block",
                        }
                    ],
                }
            ]
            for event, verb in (
                ("PreToolUse", "pre"),
                ("PostToolUse", "post"),
                ("PostToolUseFailure", "failure"),
                ("PostToolBatch", "batch"),
                *([("UserPromptSubmit", "prompt")] if prompt_capture else []),
            )
        }
    }


def claude_bootstrap_argv(
    executable: str, cli_args: tuple[str, ...], settings_path: str, session_id: str
) -> tuple[str, ...]:
    """Preserve ordinary Claude startup, with the hook settings and broker-correlated session."""
    return (executable, "--settings", settings_path, "--session-id", session_id, *cli_args)
