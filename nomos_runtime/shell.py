# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shell dispatch shared by the command executors and policy projection."""

import re

_SHELL_META = re.compile(r"[|&;<>()$`\\\"\']|\*|\?|\[|\]|\{|\}|~|\n")


def command_needs_shell(command: str) -> bool:
    """Plain commands use shlex.split with comments disabled, all others use a shell."""
    return bool(_SHELL_META.search(command))
