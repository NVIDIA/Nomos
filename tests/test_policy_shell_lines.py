# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from nomos.level_1.policy.shell import extract_shell_command_words, shell_path_policy_error
from nomos_runtime.shell_line import control_tokens


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n", ";\n"])
def test_parser_preserves_each_line_boundary(separator):
    command = f"/bin/echo first{separator}/bin/printf second"
    assert extract_shell_command_words(command) == ["/bin/echo", "/bin/printf"]


@pytest.mark.parametrize("argument", ["first line\nsecond line", "\n"])
def test_quoted_newline_remains_argument_text(argument):
    command = f'/bin/echo "{argument}" tail'
    assert control_tokens(command, "|&;()<>") == ["/bin/echo", argument, "tail"]
    assert extract_shell_command_words(command) == ["/bin/echo"]
    assert shell_path_policy_error(command) == ""


def test_backslash_newline_continues_the_same_command():
    command = "/bin/echo first \\\nsec\\\nond"
    assert control_tokens(command, "|&;()<>") == ["/bin/echo", "first", "second"]
    assert extract_shell_command_words(command) == ["/bin/echo"]


def test_quote_in_comment_does_not_hide_the_next_command():
    command = "/bin/echo first # unmatched '\n/bin/printf second"
    assert extract_shell_command_words(command) == ["/bin/echo", "/bin/printf"]


def test_embedded_hash_preserves_quotes_and_command_boundaries():
    command = "/bin/echo label#tag 'one\ntwo'\n/bin/printf three"
    assert control_tokens(command, "|&;()<>") == [
        "/bin/echo",
        "label#tag",
        "one\ntwo",
        None,
        "/bin/printf",
        "three",
    ]
    assert extract_shell_command_words(command) == ["/bin/echo", "/bin/printf"]


@pytest.mark.parametrize("prefix", ["label", "''", r"escaped\ ", "label\\\n"])
def test_hash_after_word_text_is_literal(prefix):
    command = f"/bin/echo {prefix}#tag; /bin/printf next;# ignored"
    assert extract_shell_command_words(command) == ["/bin/echo", "/bin/printf"]
