# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Check installed native adapter bytes and the executable used by the demonstration."""

import hashlib
import inspect
import subprocess
import tomllib
from pathlib import Path

import stock_client
import supervisor

from nemo_relay_nomos import worker

# Import both entry points in the assembled image. This also checks that the
# runtime copy list includes every local dependency, including the scope parser.
assert callable(stock_client.main) and callable(supervisor.main)

for packaged in Path("/kit/plugin/nemo_relay_nomos").glob("*.py"):
    installed = Path(inspect.getsourcefile(worker)).with_name(packaged.name)
    assert installed.read_bytes() == packaged.read_bytes()
registered = tomllib.loads(Path("/kit/plugin/relay-plugin.toml").read_text())["integrity"]["sha256"]
assert registered == "sha256:" + hashlib.sha256(Path(inspect.getsourcefile(worker)).read_bytes()).hexdigest()
assert (
    subprocess.check_output(["/opt/claude/claude", "--version"], text=True).strip() == "2.1.318 (Claude Code)"
)
