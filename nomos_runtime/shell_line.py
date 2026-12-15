# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Line-oriented command syntax shared by the council and executor."""

import re
import shlex
from collections.abc import Iterator

_LINE_ENDINGS = {"\n", "\r", "\r\n"}


def shell_line_problem(command: str) -> str:
    """Describe unsupported syntax without including any of the command."""
    if "\x00" in command:
        return "Shell command contains a null byte"
    if "\n" in command or "\r" in command:
        return "Shell command must be a single line"
    if "`" in command:
        return "Shell command contains unsupported backticks"
    return ""


def _logical_lines(command: str) -> Iterator[str]:
    """Split legacy command text at unquoted, unescaped line endings."""
    characters = (match[0] for match in re.finditer(r"\r\n|.", command, re.DOTALL))
    line: list[str] = []
    quote = ""
    in_comment = False
    for character in characters:
        if character in _LINE_ENDINGS and not quote:
            yield "".join(line)
            line.clear()
            in_comment = False
            continue

        if not in_comment:
            if character == "\\" and quote != "'":
                escaped = next(characters, "")
                if escaped not in _LINE_ENDINGS:
                    line.extend((character, escaped))
                continue
            if quote:
                if character == quote:
                    quote = ""
            elif character in {"'", '"'}:
                quote = character
            elif character == "#":
                # Match shlex's comment handling outside quoted text.
                in_comment = True
        line.append(character)

    yield "".join(line)


def control_tokens(command: str, punctuation: str) -> list[str | None]:
    """Tokenize commands, using None for a line boundary and strings for shell tokens."""
    tokens: list[str | None] = []
    lines = _logical_lines(command) if "\r" in command or "\n" in command else (command,)
    for index, line in enumerate(lines):
        if index:
            tokens.append(None)
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=punctuation)
            lexer.whitespace_split = True
            tokens.extend(list(lexer))
        except ValueError:
            # A line that does not lex cleanly still has a distinct boundary.
            tokens.extend(line.split())
    return tokens
