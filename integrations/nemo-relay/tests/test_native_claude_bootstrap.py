# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
import re

import pytest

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


def test_selected_matchers_are_exact_and_do_not_filter_the_native_tool_offer():
    names = ("Write", "Edit", "Bash")
    settings = claude_hook_settings(("/usr/bin/python",), 45, names)
    for event, (group,) in settings["hooks"].items():
        if event == "PostToolBatch":
            assert set(group) == {"hooks"}
            continue
        pattern = re.compile(group["matcher"])
        assert all(pattern.search(tool) for tool in names)
        assert not any(pattern.search(tool) for tool in ("Read", "BashOutput", "mcp__Edit", "edit"))
    assert set(settings) == {"hooks"}


@pytest.mark.parametrize("scope", [(), ("Bash", "Bash"), ("Bash.*",), ("a|b",), ("",)])
def test_selected_matcher_refuses_ambiguous_scopes(scope):
    with pytest.raises(ValueError):
        claude_hook_settings(("/bin/hook",), 45, scope)


def test_prompt_capture_is_explicit_and_never_filtered_by_tool():
    hooks = claude_hook_settings(("/bin/python",), 45, ("Bash",), prompt_capture=True)["hooks"]
    (entry,) = hooks.pop("UserPromptSubmit")
    assert set(entry) == {"hooks"}
    assert entry["hooks"][0]["args"] == ["prompt"]
    assert hooks == claude_hook_settings(("/bin/python",), 45, ("Bash",))["hooks"]
