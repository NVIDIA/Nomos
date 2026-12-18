# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Launch the ordinary Claude executable with operator-managed hooks and no embedded provider key."""

import json
import os
from pathlib import Path

from bridge import LOCAL_RELAY_MARKER

from nemo_relay_nomos.native_claude_bootstrap import claude_bootstrap_argv


def main():
    root = Path("/case")
    startup = json.loads((root / "startup.json").read_text())
    args = claude_bootstrap_argv(
        "/opt/claude/claude",
        tuple(startup["args"]),
        str(root / "claude-config/settings.json"),
        startup["session"],
    )
    env = dict(
        os.environ,
        HOME=str(root / "home"),
        TMPDIR=str(root / "tmp"),
        TMP=str(root / "tmp"),
        TEMP=str(root / "tmp"),
        CLAUDE_CODE_TMPDIR=str(root / "tmp"),
        XDG_RUNTIME_DIR=str(root / "run"),
        XDG_CACHE_HOME=str(root / "cache"),
        CLAUDE_CONFIG_DIR=str(root / "claude-config"),
        ANTHROPIC_BASE_URL="http://127.0.0.1:28411",
        ANTHROPIC_API_KEY=LOCAL_RELAY_MARKER,
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        DISABLE_AUTOUPDATER="1",
        DISABLE_TELEMETRY="1",
        DISABLE_ERROR_REPORTING="1",
    )
    os.chdir(startup["workdir"])
    os.execve(args[0], args, env)


if __name__ == "__main__":
    main()
