# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Parse bounded Bash source in a subprocess with no shell or external I/O."""

from __future__ import annotations

import errno
import json
import re
import sys
import time
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

    from nomos.opa.shell_analysis import ShellCommand

MAX_INPUT_BYTES = 16_384
MAX_MESSAGE_BYTES = 6 * MAX_INPUT_BYTES + 1024
MAX_NODES = 4096
MAX_COMMANDS = 256
READY = b"ready\n"

_STATEMENT_CONTAINERS = frozenset(
    {
        "program",
        "list",
        "pipeline",
        "if_statement",
        "elif_clause",
        "else_clause",
        "subshell",
        "compound_statement",
        "negated_command",
    }
)
_EXECUTABLE = re.compile(r"[a-zA-Z0-9_./+-]+\Z")
_BARE_WORD = re.compile(r"[a-zA-Z0-9_./:=,+@%!-]+\Z")


def is_bash_inline_invocation(name: str, argv: list[str]) -> bool:
    """Recognize Bash's direct inline-script forms by their first option."""
    return name == "bash" and bool(argv) and argv[0] in {"-c", "-lc", "-cl"}


def make_parser() -> Parser:
    """Load native code in the child only, before restricting its syscalls."""
    from tree_sitter import Language, Parser
    from tree_sitter_bash import language

    return Parser(Language(language()))


def _literal_argument(node: Node, raw: bytes) -> str | None:
    value = raw[node.start_byte : node.end_byte].decode()
    if _BARE_WORD.fullmatch(value):
        return value
    # Quoting an ordinary literal preserves its exact argument. Skip expansions,
    # concatenated words and source spellings whose runtime binding is ambiguous.
    if node.type == "raw_string" and value.startswith("'") and value.endswith("'"):
        if "'" not in value[1:-1]:
            return value[1:-1]
    if node.type == "string" and all(
        child.type == "string_content" for child in node.named_children
    ):
        if (
            value.startswith('"')
            and value.endswith('"')
            and not re.search(r"[\"\\$`]", value[1:-1])
        ):
            return value[1:-1]
    return None


def _command(node: Node, raw: bytes) -> ShellCommand | None:
    name = node.child_by_field_name("name")
    arguments = node.children_by_field_name("argument")
    if name is None or node.named_child_count != len(arguments) + 1:
        return None
    executable = raw[name.start_byte : name.end_byte].decode()
    basename = executable.rsplit("/", 1)[-1]
    if not basename or not _EXECUTABLE.fullmatch(executable):
        return None
    argv: list[str] = []
    for argument in arguments:
        value = _literal_argument(argument, raw)
        if value is None:
            # Incomplete argv can change option semantics, such as a later
            # reference option. Leave this entire command to other review.
            return None
        argv.append(value)
    return {"executable": executable, "name": basename, "argv": argv}


class LiteralParse(NamedTuple):
    """Literal command facts and whether a configured bound prevented further analysis."""

    commands: list[ShellCommand]
    limit_exceeded: bool = False


def parse_literal_commands(parser: Parser, command: str) -> LiteralParse:
    """Return proven facts, retaining any already collected when a limit is reached."""
    raw = command.encode()
    if len(raw) > MAX_INPUT_BYTES:
        return LiteralParse([], limit_exceeded=True)
    if not raw or b"\x00" in raw:
        return LiteralParse([])
    root = parser.parse(raw).root_node
    if root.has_error:
        return LiteralParse([])
    commands: list[ShellCommand] = []
    pending = [(root, raw, True)]
    remaining = MAX_NODES
    while pending:
        node, source, inspect_inline = pending.pop()
        remaining -= 1
        if remaining < 0:
            return LiteralParse(commands, limit_exceeded=True)
        if node.is_missing:
            return LiteralParse([])
        if node.type in _STATEMENT_CONTAINERS:
            if len(pending) + node.named_child_count > remaining:
                return LiteralParse(commands, limit_exceeded=True)
            pending.extend(
                (child, source, inspect_inline) for child in reversed(node.named_children)
            )
        elif node.type == "command":
            if node.named_child_count > remaining:
                return LiteralParse(commands, limit_exceeded=True)
            remaining -= node.named_child_count
            command_fact = _command(node, source)
            if command_fact is None:
                continue
            if len(commands) >= MAX_COMMANDS:
                return LiteralParse(commands, limit_exceeded=True)
            commands.append(command_fact)
            argv = command_fact["argv"]
            if (
                inspect_inline
                and is_bash_inline_invocation(command_fact["name"], argv)
                and len(argv) >= 2
                and not argv[1].startswith(("-", "+"))
            ):
                # Inspect one literal script level using the same node and
                # command budgets. Further nesting remains for normal review.
                if len(pending) >= remaining:
                    return LiteralParse(commands, limit_exceeded=True)
                script = argv[1].encode()
                inner = parser.parse(script).root_node
                if not inner.has_error:
                    pending.append((inner, script, False))
    return LiteralParse(commands)


def _restrict_process() -> None:
    """With only stdio inherited, deny filesystem, network and process syscalls."""
    if sys.platform != "linux":
        raise RuntimeError("The Bash parser helper requires Linux seccomp")
    import ctypes
    import resource

    memory_limit = 256 * 1024 * 1024
    _, current_hard_limit = resource.getrlimit(resource.RLIMIT_AS)
    if current_hard_limit != resource.RLIM_INFINITY:
        memory_limit = min(memory_limit, current_hard_limit)
    resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.restype = None
    # libseccomp enables no_new_privs by default when loading the filter.
    allow = 0x7FFF0000  # SCMP_ACT_ALLOW
    context = seccomp.seccomp_init(0x00050000 | errno.EPERM)  # SCMP_ACT_ERRNO
    if not context:
        raise RuntimeError("Could not create Bash parser sandbox")
    try:
        for name in (
            b"read",
            b"write",
            b"close",
            b"fstat",
            b"lseek",
            b"brk",
            b"mmap",
            b"mmap2",
            b"mprotect",
            b"munmap",
            b"mremap",
            b"madvise",
            b"futex",
            b"clock_gettime",
            b"rt_sigaction",
            b"rt_sigprocmask",
            b"rt_sigreturn",
            b"sigaltstack",
            b"exit",
            b"exit_group",
        ):
            syscall = seccomp.seccomp_syscall_resolve_name(name)
            if syscall >= 0 and seccomp.seccomp_rule_add(context, allow, syscall, 0) != 0:
                raise RuntimeError("Could not install Bash parser sandbox rule")
        if seccomp.seccomp_load(context) != 0:
            raise RuntimeError("Could not activate Bash parser sandbox")
    finally:
        seccomp.seccomp_release(context)


def _encode_reply(result: LiteralParse, parse_ms: float) -> bytes:
    """Keep a bounded prefix of complete command facts when the reply is too large."""
    response = {
        "commands": result.commands,
        "limit_exceeded": result.limit_exceeded,
        "parse_ms": parse_ms,
    }
    encoded = json.dumps(response).encode() + b"\n"
    if len(encoded) <= MAX_MESSAGE_BYTES:
        return encoded

    retained: list[ShellCommand] = []
    response["commands"] = retained
    response["limit_exceeded"] = True
    remaining = MAX_MESSAGE_BYTES - len(json.dumps(response).encode() + b"\n")
    if remaining < 0:
        raise ValueError("Bash parser reply limit cannot fit the response envelope")
    for fact in result.commands:
        # json.dumps separates list items with a comma and a space.
        size = len(json.dumps(fact).encode()) + (2 if retained else 0)
        if size > remaining:
            break
        retained.append(fact)
        remaining -= size
    return json.dumps(response).encode() + b"\n"


def main() -> None:
    parser = make_parser()
    _restrict_process()
    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    writer.write(READY)
    writer.flush()
    while line := reader.readline(MAX_MESSAGE_BYTES + 1):
        if len(line) > MAX_MESSAGE_BYTES or not line.endswith(b"\n"):
            return
        source = json.loads(line)
        if not isinstance(source, str):
            return
        start = time.perf_counter()
        result = parse_literal_commands(parser, source)
        parse_ms = (time.perf_counter() - start) * 1000
        writer.write(_encode_reply(result, parse_ms))
        writer.flush()


if __name__ == "__main__":
    main()
