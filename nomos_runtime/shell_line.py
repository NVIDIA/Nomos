# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Line-oriented command syntax shared by the council and executor."""

import shlex


def shell_line_problem(command: str) -> str:
    """Describe unsupported syntax without including any of the command."""
    if "\x00" in command:
        return "Shell command contains a null byte"
    if "\n" in command or "\r" in command:
        return "Shell command must be a single line"
    if "`" in command:
        return "Shell command contains unsupported backticks"
    return ""


def control_tokens(command: str, punctuation: str) -> list[str]:
    """Keep line breaks as separators when inspecting previously stored commands."""
    tokens: list[str] = []
    lines = command.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for index, line in enumerate(lines):
        if index:
            tokens.append("\n")
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=punctuation)
            lexer.whitespace_split = True
            tokens.extend(list(lexer))
        except ValueError:
            # A line that does not lex cleanly still has a distinct boundary.
            tokens.extend(line.split())
    return tokens
