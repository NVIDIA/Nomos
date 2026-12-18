# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shell syntax facts must not act as an executable allowlist or run commands."""

import pytest

from nomos.opa.shell_analysis import (
    MAX_COMMAND_CHARS,
    MAX_COMMAND_WORDS,
    analyze_shell_command,
)


@pytest.mark.parametrize(
    ("command", "executable", "name", "argv"),
    [
        ("git status --short", "git", "git", ["status", "--short"]),
        ("python3 script.py", "python3", "python3", ["script.py"]),
        ("npm test", "npm", "npm", ["test"]),
        (
            "/workspace/project/build/test_runner --quick",
            "/workspace/project/build/test_runner",
            "test_runner",
            ["--quick"],
        ),
        ("./build/test_runner --quick", "./build/test_runner", "test_runner", ["--quick"]),
        ("../build/test_runner --quick", "../build/test_runner", "test_runner", ["--quick"]),
        (
            "/usr/local/bin/custom-tool hello",
            "/usr/local/bin/custom-tool",
            "custom-tool",
            ["hello"],
        ),
        ("/opt/tools/echo hello", "/opt/tools/echo", "echo", ["hello"]),
        ("/workspace/build/if hello", "/workspace/build/if", "if", ["hello"]),
        ("/workspace/build/time hello", "/workspace/build/time", "time", ["hello"]),
        ("/workspace/build/VAR=x hello", "/workspace/build/VAR=x", "VAR=x", ["hello"]),
        (
            "/usr/bin/time -p ./build/test_runner",
            "/usr/bin/time",
            "time",
            ["-p", "./build/test_runner"],
        ),
        (
            "'/workspace/project/build tools/test runner' 'argument with spaces'",
            "/workspace/project/build tools/test runner",
            "test runner",
            ["argument with spaces"],
        ),
        (
            r"./build\ tools/test\ runner hello",
            "./build tools/test runner",
            "test runner",
            ["hello"],
        ),
        ("printf '%s' hello", "printf", "printf", ["%s", "hello"]),
        ("runner 'a b' c\\ d -- -rf", "runner", "runner", ["a b", "c d", "--", "-rf"]),
        ("git -c color.ui=always status", "git", "git", ["-c", "color.ui=always", "status"]),
        ("cd build", "cd", "cd", ["build"]),
        (":", ":", ":", []),
    ],
)
def test_any_literal_executable_is_analysis_input(command, executable, name, argv):
    """Eligibility for policy review does not depend on name or install directory."""
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is True
    assert len(result["commands"]) == 1
    parsed = result["commands"][0]
    assert parsed["executable"] == executable
    assert parsed["name"] == name
    assert parsed["argv"] == argv
    assert result["reason"] == ""


@pytest.mark.parametrize(
    "command",
    [
        "VAR=x sudo id",
        "VAR+=x sudo id",
        "VAR+= sudo id",
        "PATH=/custom/bin rm -rf output",
        "! sudo id",
        "time sudo id",
        "coproc sudo id",
        "if true",
        "then sudo id",
        "while true",
        "for item in output",
        "case item in",
        "function cleanup",
        "echo hello > output",
        "echo $(id)",
        "echo `id`",
        '"${TOOL}" argument',
        '"$(choose_tool)" argument',
        "`choose_tool` argument",
        "/workspace/$TOOL argument",
        "'' sudo id",
    ],
)
def test_shell_structure_is_not_mistaken_for_an_arbitrary_executable(command):
    """Removing executable restrictions must not accidentally admit shell grammar."""
    assert analyze_shell_command(command)["fully_parsed"] is False


@pytest.mark.parametrize(
    ("command", "executable", "name", "argv_prefix"),
    [
        ("sudo id " + "a " * 5000, "sudo", "sudo", ["id"]),
        ("sudo " + "a" * 16_400, "sudo", "sudo", []),
        ("sudo id 'unterminated", "sudo", "sudo", ["id"]),
        ("rm -rf output " + "a " * 5000, "rm", "rm", ["-rf", "output"]),
        ("rm -rf output " + "a" * 16_400, "rm", "rm", ["-rf", "output"]),
        ("rm -rf 'unterminated", "rm", "rm", ["-rf"]),
        ("/custom/build/sudo id " + "a " * 5000, "/custom/build/sudo", "sudo", ["id"]),
        ('./build/rm -rf "$TARGET"', "./build/rm", "rm", ["-rf"]),
    ],
)
def test_incomplete_analysis_keeps_only_proven_command_facts(
    command, executable, name, argv_prefix
):
    """Padding and malformed tails cannot erase an already known hard-deny prefix."""
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is False
    assert len(result["commands"]) == 1
    parsed = result["commands"][0]
    assert parsed["executable"] == executable
    assert parsed["name"] == name
    assert parsed["argv"][: len(argv_prefix)] == argv_prefix
    assert len(parsed["argv"]) <= 4096


def test_character_limit_does_not_turn_partial_word_into_a_destructive_option():
    # The bounded prefix ends at --force, but the real argument continues.
    # Treating the cut word as complete would invent a force option.
    prefix = "rm -r "
    command = prefix + " " * (16_384 - len(prefix) - len("--force")) + "--force-not-an-option"
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is False
    assert result["commands"][0]["name"] == "rm"
    assert result["commands"][0]["argv"] == ["-r"]


def test_analyzing_a_literal_command_does_not_execute_it(tmp_path):
    """The proposed executable may be nonexistent; analysis has no process effects."""
    marker = tmp_path / "analysis-must-not-create-this"
    result = analyze_shell_command(f"/usr/bin/touch {marker}")
    assert result["fully_parsed"] is True
    assert not marker.exists()


def test_exact_character_limit_keeps_complete_final_argument():
    command = "runner " + "a" * (MAX_COMMAND_CHARS - len("runner "))
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is True
    assert result["commands"][0]["argv"] == [command[len("runner ") :]]


def test_exact_word_limit_is_supported_but_next_word_is_incomplete_analysis():
    command = "runner " + "a " * (MAX_COMMAND_WORDS - 1)
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is True
    assert len(result["commands"][0]["argv"]) == MAX_COMMAND_WORDS - 1
    beyond = analyze_shell_command(command + "a")
    assert beyond["fully_parsed"] is False
    assert beyond["commands"][0]["executable"] == "runner"


def test_character_limit_cannot_invent_a_denylisted_executable_from_partial_word():
    # At the character bound this token spells sudo, but its full spelling is
    # sudo-not-the-command. No executable word was completed before truncation.
    command = " " * (MAX_COMMAND_CHARS - len("sudo")) + "sudo-not-the-command"
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is False
    assert result["commands"] == []


@pytest.mark.parametrize(
    ("command", "explanation"),
    [
        (None, "nonempty shell command"),
        ("", "nonempty shell command"),
        ('cat "$TARGET"', "Variable-expansion"),
        ('cat "${TARGET}"', "Variable-expansion"),
        ("echo $((1 + 2))", "Arithmetic-expansion"),
        ("echo $(id)", "Command-substitution"),
        ('echo "$(id)"', "Command-substitution"),
        ('echo "$((1 + 2))"', "Arithmetic-expansion"),
        ("echo `id`", "Command-substitution"),
        ("echo hi &> out", "redirection"),
        ("echo hi > out", "redirection"),
        ("cat *.txt", "Globbing"),
        ("cat ~/file", "Home-directory"),
        ("(echo hi)", "grouping"),
        ("echo hi # comment", "comment"),
        ("echo hi\rid", "Multiple lines"),
        ("echo hi\x00", "NUL bytes"),
        ("echo 'unterminated", "Unterminated quoting"),
        ("echo incomplete\\", "incomplete escape"),
        ("VAR=x runner", "assignment prefixes"),
        ("time runner", "reserved-word prefixes"),
        ("echo " + "a" * MAX_COMMAND_CHARS, "character limit"),
        ("echo " + "a " * MAX_COMMAND_WORDS, "word limit"),
    ],
)
def test_incomplete_reason_identifies_the_limitation_without_claiming_policy(command, explanation):
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is False
    assert explanation in result["reason"]
    assert "approval" not in result["reason"]
    assert "forbidden" not in result["reason"]
    assert "supported" not in result


def test_analysis_reason_does_not_echo_private_command_material():
    marker = "private-argument-marker"
    result = analyze_shell_command(f'cat "$TARGET" {marker}')
    assert result["fully_parsed"] is False
    assert "Variable-expansion" in result["reason"]
    assert marker not in result["reason"]
    assert "$TARGET" not in result["reason"]


@pytest.mark.parametrize("separator", [";", "&&", "||", "\n", "|", "|&", "&"])
def test_literal_lists_describe_every_command_without_moving_arguments(separator):
    result = analyze_shell_command(f"ls -l sample.txt {separator} rm -- sample.txt")
    assert result == {
        "fully_parsed": True,
        "commands": [
            {"executable": "ls", "name": "ls", "argv": ["-l", "sample.txt"]},
            {"executable": "rm", "name": "rm", "argv": ["--", "sample.txt"]},
        ],
        "reason": "",
    }


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("echo 'hello; sudo id'", ["hello; sudo id"]),
        ('echo "hello && rm -rf sample"', ["hello && rm -rf sample"]),
        ('echo "hello |& sudo id &"', ["hello |& sudo id &"]),
        (r"echo hello\| sudo\ id\&", ["hello|", "sudo id&"]),
        (r"echo hello\; sudo\ id", ["hello;", "sudo id"]),
        ("echo 'a\nb'", ["a\nb"]),
        ("echo '$TARGET'", ["$TARGET"]),
        (r"echo \$TARGET", ["$TARGET"]),
        ("echo '#' a#b", ["#", "a#b"]),
        ("echo 'a'\"b\"", ["ab"]),
    ],
)
def test_quoted_or_escaped_syntax_remains_literal_argument_data(command, expected):
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is True
    assert result["commands"] == [{"executable": "echo", "name": "echo", "argv": expected}]


@pytest.mark.parametrize("operator", ["&&", "||", "|", "|&"])
def test_literal_lists_accept_blank_lines_after_conditional_or_pipeline_operators(operator):
    result = analyze_shell_command(f"\n echo ok {operator}\n\n rm file;\n")
    assert result["fully_parsed"] is True
    assert [item["name"] for item in result["commands"]] == ["echo", "rm"]


@pytest.mark.parametrize(
    ("command", "names"),
    [("echo ok &", ["echo"]), ("echo ok &\n", ["echo"]), ("echo ok&cat file&", ["echo", "cat"])],
)
def test_background_lists_allow_a_trailing_terminator(command, names):
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is True
    assert [item["name"] for item in result["commands"]] == names


def test_mixed_pipelines_and_lists_preserve_each_programs_arguments():
    result = analyze_shell_command("printf hello|cat -n |& head -1 && echo done & wait")
    assert result["fully_parsed"] is True
    assert [(item["name"], item["argv"]) for item in result["commands"]] == [
        ("printf", ["hello"]),
        ("cat", ["-n"]),
        ("head", ["-1"]),
        ("echo", ["done"]),
        ("wait", []),
    ]


@pytest.mark.parametrize(
    "command",
    [
        "echo ok &&",
        "echo ok ||",
        "echo ok |",
        "echo ok |&",
        "echo ok | ; sudo id",
        "echo ok & | sudo id",
        "echo ok |& & sudo id",
        "echo ok &| sudo id",
        "echo ok && ; sudo id",
        "echo ok || || sudo id",
        "echo ok; ; sudo id",
        "echo ok;; sudo id",
        "echo ok;& sudo id",
        "echo ok &&& sudo id",
        "echo ok ||| sudo id",
        "; sudo id",
        "&& sudo id",
        "| sudo id",
        "|& sudo id",
        "& sudo id",
    ],
)
def test_malformed_lists_do_not_claim_completion_or_invent_later_commands(command):
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is False
    assert result["reason"]
    assert all(item["name"] == "echo" for item in result["commands"])


@pytest.mark.parametrize(
    ("command", "expected_names"),
    [
        ("echo ok; echo 'unterminated; sudo id", ["echo", "echo"]),
        ("echo ok; cat <<'END'\nsudo id\nEND", ["echo", "cat"]),
        ("echo ok; bash -c 'sudo id; rm file'", ["echo", "bash"]),
        ("echo ok; f() { sudo id; }; f", ["echo"]),
        ("echo ok; sudo() { echo no; }; sudo", ["echo"]),
        ("echo ok; if true; then sudo id; fi", ["echo"]),
        ("echo ok; cat $(echo '; sudo id'); rm file", ["echo", "cat"]),
        ("echo ok; cat < file; sudo id", ["echo", "cat"]),
        ("echo ok | cat $FILE; sudo id", ["echo", "cat"]),
        ("echo ok & cat $FILE; sudo id", ["echo", "cat"]),
        ("echo ok &>file; sudo id", ["echo"]),
        ("echo ok &>>file; sudo id", ["echo"]),
        ("echo ok; cat # comment; sudo id", ["echo", "cat"]),
        ("echo ok; cat *.txt; sudo id", ["echo", "cat"]),
    ],
)
def test_unsupported_tail_stops_facts_before_nested_or_unproven_commands(command, expected_names):
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is False
    assert [item["name"] for item in result["commands"]] == expected_names


@pytest.mark.parametrize("option", ["-c", "-lc", "-cl"])
def test_inline_bash_requires_deeper_analysis_and_retains_later_literal_commands(option):
    result = analyze_shell_command(f"bash {option} 'printf inside'; printf outside")

    assert result["fully_parsed"] is False
    assert result["reason"] == "A Bash inline script requires separate analysis."
    assert result["commands"] == [
        {"executable": "bash", "name": "bash", "argv": [option, "printf inside"]},
        {"executable": "printf", "name": "printf", "argv": ["outside"]},
    ]
    assert analyze_shell_command("bash --version")["fully_parsed"] is True


@pytest.mark.parametrize("separator", [";", "|", "|&", "&"])
def test_list_word_limit_is_shared_across_commands(separator):
    command = f"echo ok{separator} runner " + "a " * (MAX_COMMAND_WORDS - 3)
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is True
    assert sum(1 + len(item["argv"]) for item in result["commands"]) == MAX_COMMAND_WORDS
    beyond = analyze_shell_command(command + "extra")
    assert beyond["fully_parsed"] is False
    assert "word limit" in beyond["reason"]
    assert sum(1 + len(item["argv"]) for item in beyond["commands"]) <= MAX_COMMAND_WORDS


@pytest.mark.parametrize("separator", [";", "|", "|&", "&"])
def test_list_character_limit_does_not_invent_a_later_executable(separator):
    prefix = f"echo ok{separator} "
    command = prefix + " " * (MAX_COMMAND_CHARS - len(prefix) - 4) + "sudo-not-the-command"
    result = analyze_shell_command(command)
    assert result["fully_parsed"] is False
    assert "character limit" in result["reason"]
    assert result["commands"] == [{"executable": "echo", "name": "echo", "argv": ["ok"]}]


def test_command_count_is_also_bounded_by_the_shared_word_limit():
    result = analyze_shell_command("x;" * MAX_COMMAND_WORDS)
    assert result["fully_parsed"] is True
    assert len(result["commands"]) == MAX_COMMAND_WORDS
    beyond = analyze_shell_command("x;" * MAX_COMMAND_WORDS + "sudo id")
    assert beyond["fully_parsed"] is False
    assert len(beyond["commands"]) == MAX_COMMAND_WORDS
    assert "word limit" in beyond["reason"]


@pytest.mark.parametrize(
    ("suffix", "argv"),
    [
        ("2> log", ["%s"]),
        ("2 > log", ["%s", "2"]),
        ("12>>log", ["%s"]),
        ("'2'>log", ["%s", "2"]),
        ('"2">log', ["%s", "2"]),
        (r"\2>log", ["%s", "2"]),
        (r"name\ 2>log", ["%s", "name 2"]),
        ("2>&1", ["%s"]),
        ("2&>log", ["%s", "2"]),
        ("2&>>log", ["%s", "2"]),
    ],
)
def test_redirection_descriptor_is_not_a_proven_program_argument(suffix, argv):
    result = analyze_shell_command("printf '%s' " + suffix)
    assert result["fully_parsed"] is False
    assert result["commands"] == [{"executable": "printf", "name": "printf", "argv": argv}]
