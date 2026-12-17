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
    """Strip word-initial comments and split at unquoted, unescaped line endings."""
    characters = (match[0] for match in re.finditer(r"\r\n|.", command, re.DOTALL))
    line: list[str] = []
    quote = ""
    in_comment = False
    in_word = False
    for character in characters:
        if character in _LINE_ENDINGS and not quote:
            yield "".join(line)
            line.clear()
            in_comment = False
            in_word = False
            continue

        if in_comment:
            continue
        if character == "\\" and quote != "'":
            escaped = next(characters, "")
            if escaped not in _LINE_ENDINGS:
                line.extend((character, escaped))
                in_word = True
            continue
        if quote:
            if character == quote:
                quote = ""
        elif character in {"'", '"'}:
            quote = character
            in_word = True
        elif character == "#" and not in_word:
            in_comment = True
            continue
        else:
            in_word = character not in " \t|&;()<>"
        line.append(character)

    yield "".join(line)


def control_tokens(command: str, punctuation: str) -> list[str | None]:
    """Tokenize commands, using None for a line boundary and strings for shell tokens."""
    tokens: list[str | None] = []
    lines = _logical_lines(command) if any(c in command for c in "\r\n#") else (command,)
    for index, line in enumerate(lines):
        if index:
            tokens.append(None)
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=punctuation)
            lexer.commenters = ""  # Only the scanner knows whether # starts a word.
            lexer.whitespace_split = True
            tokens.extend(list(lexer))
        except ValueError:
            # A line that does not lex cleanly still has a distinct boundary.
            tokens.extend(line.split())
    return tokens
