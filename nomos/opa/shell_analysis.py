# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded facts about literal shell command lists, not executable authorization.

Any literal executable name or path can be described. Literal commands may be
separated by &&, ||, ;, LF newlines, pipelines (| or |&) or background &.
Assignments, reserved shell
syntax, expansion and other composition remain incomplete; policy decides
whether the resulting executable/arguments are forbidden or need review.
Neither tokenization nor an absolute path establishes what a program will do.
The application still owns its folder and runtime execution boundary.
"""

from __future__ import annotations

import io
import re
import shlex
from collections.abc import Iterator
from typing import NamedTuple, TypedDict

from .shell_parser_worker import is_bash_inline_invocation

MAX_COMMAND_CHARS = 16_384
MAX_COMMAND_WORDS = 4096

# Grammar prefixes, not an executable allowlist. Quoted/escaped spellings may
# conservatively require review because shlex does not retain quote provenance.
_RESERVED_PREFIXES = {
    "!",
    "time",
    "coproc",
    "if",
    "then",
    "elif",
    "else",
    "fi",
    "for",
    "select",
    "in",
    "do",
    "done",
    "while",
    "until",
    "case",
    "esac",
    "function",
}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
_UNSUPPORTED = re.compile(r"[$`\n\r\x00(){}<>|&;*?\[\]~]")
_TIMEOUT_DURATION = re.compile(r"[0-9]+(?:\.[0-9]+)?[smhd]?")


class ShellCommand(TypedDict):
    """Proposed executable spelling and arguments; no filesystem identity claim."""

    executable: str
    name: str
    argv: list[str]


class ShellAnalysis(TypedDict):
    """Finite JSON facts consumed by Rego, independently of its policy decision."""

    fully_parsed: bool
    commands: list[ShellCommand]
    reason: str


def add_timeout_command_facts(analysis: ShellAnalysis) -> None:
    """Add the literal child of positional timeout invocations after parsing.

    An unsupported timeout form preserves the known facts and prevents the
    proposal from qualifying for an approval fast path.
    """
    commands = analysis["commands"]
    known_commands: set[tuple[str, tuple[str, ...]]] | None = None
    for command in tuple(commands):
        if command["name"] != "timeout":
            continue

        argv = command["argv"]
        if len(argv) < 2 or not _TIMEOUT_DURATION.fullmatch(argv[0]):
            analysis["fully_parsed"] = False
            analysis["reason"] = analysis["reason"] or (
                "Timeout analysis requires a literal duration followed by an executable."
            )
            continue

        executable = argv[1]
        name = executable.rsplit("/", 1)[-1]
        if not name or executable.startswith("-") or _UNSUPPORTED.search(executable):
            analysis["fully_parsed"] = False
            analysis["reason"] = analysis["reason"] or (
                "Could not determine the executable launched by timeout."
            )
            continue

        child: ShellCommand = {"executable": executable, "name": name, "argv": argv[2:]}
        if known_commands is None:
            known_commands = {(item["executable"], tuple(item["argv"])) for item in commands}
        key = (executable, tuple(child["argv"]))
        if key not in known_commands:
            commands.append(child)
            known_commands.add(key)
        if name == "timeout" or is_bash_inline_invocation(name, child["argv"]):
            analysis["fully_parsed"] = False
            analysis["reason"] = analysis["reason"] or (
                "A timeout child launches another command that requires separate analysis."
            )


class _CharacterLimitError(ValueError):
    """Stop lexing before a truncated token could be mistaken for a whole word."""


class _CommandReader(io.StringIO):
    """Bound lexer input while preserving only words completed before the limit.

    A synthetic EOF could make a partial option look complete. Raising instead
    lets shlex discard the unfinished word while earlier yielded words survive.
    The ordinary EOF of a command within the bound retains normal semantics.
    """

    def __init__(self, command: str, limit: int):
        super().__init__(command[:limit])
        self.limit = limit
        self.truncated = len(command) > limit

    def read(self, size: int | None = -1) -> str:
        if size == 0:
            return ""
        if self.truncated and self.tell() >= self.limit:
            raise _CharacterLimitError
        return super().read(size)


def _syntax_limitation(command: str) -> str:
    """Explain conservative grammar limits without echoing command data or secrets.

    Quote provenance is not retained by shlex. Metacharacters inside quotes may
    therefore trigger the same conservative explanation as active shell syntax.
    Policy owns the final verdict and any instructions for the agent to retry.
    """
    for pattern, reason in (
        (r"\x00", "NUL bytes cannot be analyzed as a shell command."),
        (r"[\n\r]", "Multiple lines cannot be fully analyzed."),
        (r"\$\(\(", "Arithmetic-expansion syntax cannot be fully analyzed."),
        (r"\$\(|`", "Command-substitution syntax cannot be fully analyzed."),
        (r"\$", "Variable-expansion syntax ($NAME or ${NAME}) cannot be fully analyzed."),
        (r"[;|&]", "Shell composition outside the literal-list grammar cannot be fully analyzed."),
        (r"[<>]", "Shell redirection cannot be fully analyzed."),
        (r"[*?\[\]]", "Globbing or pattern syntax cannot be fully analyzed."),
        (r"~", "Home-directory expansion cannot be fully analyzed."),
        (r"[(){}]", "Shell grouping syntax cannot be fully analyzed."),
        (r"#", "Shell comment syntax cannot be fully analyzed."),
    ):
        if re.search(pattern, command):
            return reason
    return ""


class _CommandSpan(NamedTuple):
    """A source span ending at a proven list boundary, or one opaque final tail."""

    start: int
    end: int
    literal: bool
    reason: str = ""


def _literal_list_spans(command: str) -> Iterator[_CommandSpan]:
    """Locate list separators without interpreting quoted or escaped characters.

    This recognizes only a finite literal-list grammar, not arbitrary Bash.
    At the first unsupported construct, hand the entire remaining tail to the
    conservative simple-command analyzer and stop. Consequently separators in
    substitutions, scripts, functions or here-documents cannot invent commands.
    One extra source character preserves truncated-word detection at the bound.
    """
    source = command[:MAX_COMMAND_CHARS]
    start = index = word_offset = 0
    quote = ""
    needs_command = False
    word_start = True
    while index < len(source):
        char = source[index]
        if word_start and char not in " \t":
            word_offset = index
        if char == "\x00":
            yield _CommandSpan(start, len(command), False)
            return
        if quote == "'":
            if char == "'":
                quote = ""
            index += 1
            continue
        if char == "\\":
            following = source[index + 1 : index + 2]
            # shlex's double-quote escape rules differ from Bash for $ and `.
            # Keep those forms, and line continuations, on the opaque path.
            if not following or following in "\r\n" or (quote == '"' and following in "$`"):
                reason = ""
                if following in {"\r", "\n"}:
                    reason = "Shell line continuations cannot be fully analyzed."
                elif quote == '"' and following in {"$", "`"}:
                    reason = "Double-quoted expansion escapes cannot be fully analyzed."
                yield _CommandSpan(start, len(command), False, reason)
                return
            word_start = False
            index += 2
            continue
        if quote == '"':
            if char == '"':
                quote = ""
            elif char in "$`":
                syntax = source[index : index + 3] if char == "$" else char
                yield _CommandSpan(start, len(command), False, _syntax_limitation(syntax))
                return
            index += 1
            continue
        if char in "'\"":
            quote = char
            word_start = False
            index += 1
            continue
        if char in " \t":
            word_start = True
            index += 1
            continue
        if char in "<>":
            # Bash removes an unquoted, attached numeric descriptor from argv.
            # Stop at the source boundary; shlex otherwise emits it as an argument.
            descriptor = source[word_offset:index]
            end = word_offset if descriptor.isascii() and descriptor.isdecimal() else index
            yield _CommandSpan(start, end, False, "Shell redirection cannot be fully analyzed.")
            return
        if char in "$`(){}*?[]~\r" or (char == "#" and word_start):
            syntax = source[index : index + 3] if char == "$" else char
            yield _CommandSpan(start, len(command), False, _syntax_limitation(syntax))
            return
        if char in ";&|\n":
            operator = char
            if char in "&|":
                pair = source[index : index + 2]
                if pair == "&>":
                    # &> and &>> redirect output; they do not start another command.
                    yield _CommandSpan(
                        start, index, False, "Shell redirection cannot be fully analyzed."
                    )
                    return
                if pair in {"&&", "||", "|&"}:
                    operator = pair
            elif char == ";" and source[index + 1 : index + 2] in {";", "&"}:
                yield _CommandSpan(start, len(command), False)
                return
            if source[start:index].strip(" \t"):
                yield _CommandSpan(start, index, True)
                needs_command = operator in {"&&", "||", "|", "|&"}
            elif operator != "\n":
                yield _CommandSpan(
                    start, index, False, "A shell list operator is missing a command."
                )
                return
            # Blank lines after conditional/pipeline operators are not empty commands.
            index += len(operator)
            start = index
            word_start = True
            continue
        word_start = False
        index += 1
    if len(command) > MAX_COMMAND_CHARS:
        yield _CommandSpan(
            start, len(command), False, "Command exceeds the analysis character limit."
        )
    elif quote or source[start:].strip(" \t"):
        yield _CommandSpan(start, len(source), not quote)
    elif needs_command:
        yield _CommandSpan(start, len(source), False, "A shell list operator is missing a command.")


def analyze_shell_command(command: object) -> ShellAnalysis:
    """Describe literal command lists within shared character and word bounds.

    Separators do not transfer arguments between commands. Every possible
    literal command in a supported list or pipeline is inspected without predicting
    exit codes, stream contents, scheduling or filesystem effects. Unsupported
    tails retain only established prefix facts and keep ``fully_parsed`` false;
    OPA/Council still decide policy.
    """
    if not isinstance(command, str) or not command:
        return _analyze_simple_command(command)
    bounded = command[: MAX_COMMAND_CHARS + 1]
    if len(command) <= MAX_COMMAND_CHARS and not bounded.strip():
        return _analyze_simple_command(bounded)
    commands: list[ShellCommand] = []
    remaining_words = MAX_COMMAND_WORDS
    needs_inline_review = False
    for span in _literal_list_spans(bounded):
        parsed = _analyze_simple_command(
            bounded[span.start : span.end],
            character_limit=MAX_COMMAND_CHARS - span.start,
            word_limit=remaining_words,
            literal_syntax=span.literal,
        )
        commands.extend(parsed["commands"])
        if not span.literal or span.reason or not parsed["fully_parsed"]:
            return {
                "fully_parsed": False,
                "commands": commands,
                "reason": span.reason
                or parsed["reason"]
                or "Shell syntax cannot be fully analyzed.",
            }
        remaining_words -= sum(1 + len(item["argv"]) for item in parsed["commands"])
        needs_inline_review |= any(
            is_bash_inline_invocation(item["name"], item["argv"]) for item in parsed["commands"]
        )
    return {
        "fully_parsed": not needs_inline_review,
        "commands": commands,
        "reason": "A Bash inline script requires separate analysis." if needs_inline_review else "",
    }


def _analyze_simple_command(
    command: object,
    *,
    character_limit: int = MAX_COMMAND_CHARS,
    word_limit: int = MAX_COMMAND_WORDS,
    literal_syntax: bool = False,
) -> ShellAnalysis:
    """Describe a bounded single command without restricting executable names.

    Bare names, absolute paths and cwd-relative paths are all eligible for
    policy/model review. No execution, filesystem or PATH lookup occurs here.
    Unsupported syntax, incomplete parsing or a resource limit never produces
    ``fully_parsed=True``. Proven literal prefixes remain available for
    restrictive policy rules when parsing later fails; partial words are never retained.
    """
    unknown: ShellAnalysis = {
        "fully_parsed": False,
        "commands": [],
        "reason": "A nonempty shell command string is required for analysis.",
    }
    if not isinstance(command, str) or not command.strip():
        return unknown
    stream = _CommandReader(command, character_limit)
    # Skip only leading source whitespace, preserving the reader's original
    # offsets and character bound. A quoted newline is an executable spelling,
    # not a blank line. Later newlines must remain command-boundary tokens so
    # options belonging to a later command cannot become deny facts here.
    prefix = command[:character_limit]
    stream.seek(len(prefix) - len(prefix.lstrip(" \t\r\n")))
    lexer = shlex.shlex(stream, posix=True, punctuation_chars="();<>|&\r\n")
    lexer.whitespace = " \t"
    lexer.whitespace_split = True
    lexer.commenters = ""
    words: list[str] = []
    complete = not stream.truncated
    limitation = "Command exceeds the analysis character limit." if stream.truncated else ""
    try:
        for word in lexer:
            if len(words) >= word_limit:
                complete = False
                limitation = limitation or "Command exceeds the analysis word limit."
                break
            words.append(word)
    except _CharacterLimitError:
        complete = False
        limitation = "Command exceeds the analysis character limit."
    except ValueError:
        complete = False
        limitation = (
            limitation or "Unterminated quoting or an incomplete escape prevents full analysis."
        )
    if not literal_syntax:
        limitation = limitation or _syntax_limitation(command[:character_limit])
    unknown["reason"] = limitation or "No literal executable could be identified."
    if not words:
        return unknown
    if not literal_syntax and len(words) > 1 and words[1].startswith("("):
        # A function definition is not an invocation of its name. The opaque
        # tail may also contain quoted '(' arguments; omitting facts is safer
        # than treating unparsed grammar as an executable call.
        return unknown
    executable = words[0]
    name = executable.rsplit("/", 1)[-1]
    if (
        not name
        or executable in _RESERVED_PREFIXES
        or _ASSIGNMENT.match(executable)
        or _UNSUPPORTED.search(executable)
        or "#" in executable
    ):
        if not limitation:
            if _ASSIGNMENT.match(executable):
                unknown["reason"] = "Shell assignment prefixes cannot be fully analyzed."
            elif executable in _RESERVED_PREFIXES:
                unknown["reason"] = "Shell reserved-word prefixes cannot be fully analyzed."
        return unknown
    # Retain only a proven literal prefix for restrictive policy rules. For example,
    # rm -rf "$TARGET" is opaque overall, but its executable and destructive
    # options are already unambiguous. Stop before any expansion/separator;
    # an earlier dynamic word might expand to -- and change option parsing.
    literal_prefix = []
    for word in words[1:]:
        if _UNSUPPORTED.search(word) or "#" in word:
            break
        literal_prefix.append(word)
    fully_parsed = complete and not limitation
    return {
        "fully_parsed": bool(fully_parsed),
        "commands": [
            {
                "executable": executable,
                "name": name,
                "argv": words[1:] if fully_parsed else literal_prefix,
            }
        ],
        "reason": "" if fully_parsed else unknown["reason"],
    }
