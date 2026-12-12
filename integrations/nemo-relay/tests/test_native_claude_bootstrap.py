# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
from nemo_relay_nomos.native_claude_bootstrap import claude_bootstrap_argv, claude_hook_settings


def test_bootstrap_keeps_native_permissions_and_tools_with_wildcard_hooks():
    settings = claude_hook_settings(("/usr/bin/python", "a hook.py"), 45)
    assert set(settings) == {"hooks"}
    assert set(settings["hooks"]) == {"PreToolUse", "PostToolUse", "PostToolUseFailure", "PostToolBatch"}
    (batch,) = settings["hooks"]["PostToolBatch"]
    assert set(batch) == {"hooks"} and batch["hooks"][0]["args"] == ["a hook.py", "batch"]
    for event, verb in (("PreToolUse", "pre"), ("PostToolUse", "post"), ("PostToolUseFailure", "failure")):
        (group,) = settings["hooks"][event]
        assert group == {
            "matcher": ".*",
            "hooks": [
                {
                    "type": "command",
                    "command": "/usr/bin/python",
                    "args": ["a hook.py", verb],
                    "timeout": 45,
                    "onFailure": "block",
                }
            ],
        }


def test_bootstrap_preserves_stock_cli_args_and_does_not_depend_on_start_directory():
    arguments = ("--model", "demo", "--print", "Read the build instructions.")
    assert claude_bootstrap_argv("/usr/local/bin/claude", arguments, "/run/hooks.json", "session") == (
        "/usr/local/bin/claude",
        "--settings",
        "/run/hooks.json",
        "--session-id",
        "session",
        *arguments,
    )
