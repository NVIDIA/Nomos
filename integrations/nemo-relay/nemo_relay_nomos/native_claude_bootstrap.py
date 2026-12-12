# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared configuration for starting Claude before its first tool offer is available."""

from __future__ import annotations


def claude_hook_settings(hook_command: tuple[str, ...], timeout: float) -> dict:
    """Register native lifecycle hooks without changing Claude's permissions or tool inventory."""
    return {
        "hooks": {
            event: [
                {
                    **({"matcher": ".*"} if event != "PostToolBatch" else {}),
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
            )
        }
    }


def claude_bootstrap_argv(
    executable: str, cli_args: tuple[str, ...], settings_path: str, session_id: str
) -> tuple[str, ...]:
    """Preserve ordinary Claude startup, with the hook settings and broker-correlated session."""
    return (executable, "--settings", settings_path, "--session-id", session_id, *cli_args)
