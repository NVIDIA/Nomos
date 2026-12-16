# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded, single-flight client for the isolated Bash parser subprocess."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import Literal, NamedTuple

from . import shell_parser_worker
from .shell_analysis import ShellCommand

logger = logging.getLogger(__name__)

PARSE_TIMEOUT_SECONDS = 0.025
STARTUP_TIMEOUT_SECONDS = 2.0
RESTART_DELAY_SECONDS = 1.0

ShellParserOutcome = Literal[
    "parsed", "unresolved", "limit_exceeded", "busy", "unavailable", "timeout", "error"
]


class ShellParserResult(NamedTuple):
    """Status and additional restrictive facts; never authority for a fast path."""

    outcome: ShellParserOutcome
    commands: list[ShellCommand]
    parse_ms: float | None = None


class ShellParser:
    """Supervise one warm child and skip saturated requests instead of queuing them."""

    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None
        self._startup: asyncio.Task[None] | None = None
        self._stopping: asyncio.subprocess.Process | None = None
        self._restart_at = 0.0
        self._busy = False
        self._closed = False

    def _start_later(self) -> None:
        if (
            sys.platform != "linux"
            or self._closed
            or self._process is not None
            or time.monotonic() < self._restart_at
            or (self._stopping is not None and self._stopping.returncode is None)
            or (self._startup is not None and not self._startup.done())
        ):
            return
        self._startup = asyncio.create_task(self._launch())

    async def start(self) -> None:
        """Warm the child during Council initialization; failure preserves old analysis."""
        if sys.platform != "linux":
            logger.warning(
                "Bash parser fallback requires a Linux Council host with libseccomp.so.2"
            )
            return
        self._start_later()
        if self._startup is not None:
            await asyncio.shield(self._startup)

    def _retire(self, process: asyncio.subprocess.Process) -> None:
        self._process = None
        self._stopping = process
        self._restart_at = time.monotonic() + RESTART_DELAY_SECONDS
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

    async def _launch(self) -> None:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                str(Path(shell_parser_worker.__file__).resolve()),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                cwd="/",
                env={},
                close_fds=True,
                limit=shell_parser_worker.MAX_MESSAGE_BYTES,
            )
            assert process.stdout is not None
            async with asyncio.timeout(STARTUP_TIMEOUT_SECONDS):
                if await process.stdout.readuntil(b"\n") != shell_parser_worker.READY:
                    raise ValueError("Invalid Bash parser startup response")
            self._process = process
        except asyncio.CancelledError:
            if process is not None:
                self._retire(process)
            raise
        except (
            OSError,
            ValueError,
            TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ) as exc:
            logger.warning(
                "Bash parser helper failed to start (%s); check that the Council Python "
                "environment has the shell-parser extra and can load libseccomp.so.2 "
                "and activate seccomp.",
                type(exc).__name__,
            )
            self._restart_at = time.monotonic() + RESTART_DELAY_SECONDS
            if process is not None:
                self._retire(process)

    async def analyze(self, command: str) -> ShellParserResult:
        """Give one bounded request to the child without shell expansion or disk reads."""
        if len(command) > shell_parser_worker.MAX_INPUT_BYTES:
            return ShellParserResult("limit_exceeded", [])
        if not command or "\x00" in command:
            return ShellParserResult("unresolved", [])
        try:
            if len(command.encode()) > shell_parser_worker.MAX_INPUT_BYTES:
                return ShellParserResult("limit_exceeded", [])
        except UnicodeEncodeError:
            return ShellParserResult("unresolved", [])
        if self._closed:
            return ShellParserResult("unavailable", [])
        if self._busy:
            return ShellParserResult("busy", [])
        process = self._process
        if process is not None and process.returncode is not None:
            self._retire(process)
            process = None
        if process is None:
            self._start_later()
            return ShellParserResult("unavailable", [])
        assert process.stdin is not None and process.stdout is not None
        self._busy = True
        try:
            async with asyncio.timeout(PARSE_TIMEOUT_SECONDS):
                process.stdin.write(json.dumps(command).encode() + b"\n")
                await process.stdin.drain()
                reply = await process.stdout.readuntil(b"\n")
            return _read_result(reply)
        except asyncio.CancelledError:
            self._retire(process)
            raise
        except TimeoutError:
            # Retire the child to stop an over-budget parse and discard any
            # partial reply before another request can use the pipe.
            self._retire(process)
            return ShellParserResult("timeout", [])
        except (
            OSError,
            ValueError,
            RecursionError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            self._retire(process)
            return ShellParserResult("error", [])
        finally:
            self._busy = False

    async def aclose(self) -> None:
        self._closed = True
        if self._startup is not None:
            await asyncio.shield(self._startup)
        if self._process is not None:
            self._retire(self._process)
        if self._stopping is not None:
            await self._stopping.wait()


def _read_result(reply: bytes) -> ShellParserResult:
    if len(reply) > shell_parser_worker.MAX_MESSAGE_BYTES:
        raise ValueError("Oversized Bash parser response")
    reply_obj = json.loads(reply)
    if not isinstance(reply_obj, dict) or reply_obj.keys() != {
        "commands",
        "limit_exceeded",
        "parse_ms",
    }:
        raise ValueError("Invalid Bash parser response")
    raw, parse_ms = reply_obj["commands"], reply_obj["parse_ms"]
    limit_exceeded = reply_obj["limit_exceeded"]
    if type(parse_ms) not in (int, float) or not 0 <= parse_ms <= 1000:
        raise ValueError("Invalid Bash parser timing")
    if (
        type(limit_exceeded) is not bool
        or not isinstance(raw, list)
        or len(raw) > shell_parser_worker.MAX_COMMANDS
    ):
        raise ValueError("Invalid Bash parser response")
    commands: list[ShellCommand] = []
    for item in raw:
        if not isinstance(item, dict) or item.keys() != {"executable", "name", "argv"}:
            raise ValueError("Invalid Bash parser command fact")
        executable, name, argv = item["executable"], item["name"], item["argv"]
        if (
            not isinstance(executable, str)
            or not isinstance(name, str)
            or not name
            or executable.rsplit("/", 1)[-1] != name
            or not isinstance(argv, list)
            or not all(isinstance(arg, str) for arg in argv)
        ):
            raise ValueError("Invalid Bash parser command fact")
        commands.append({"executable": executable, "name": name, "argv": argv})
    if limit_exceeded:
        return ShellParserResult("limit_exceeded", commands, parse_ms)
    return ShellParserResult("parsed" if commands else "unresolved", commands, parse_ms)
