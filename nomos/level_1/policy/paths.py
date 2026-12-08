# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Path extraction helpers for deterministic policy checks.

Two kinds of references are extracted from a command and its metadata:

* **literal path references** (:func:`normalized_path_references`): tokens
  that name a path outright. Fully quoted or escaped metacharacters stay
  literal, so ``grep '.*'`` is a regular expression, not a glob.
* **glob references** (:func:`normalized_glob_references`): words
  carrying a POSIX pathname-expansion metacharacter (``*``, ``?``, ``[``) that
  the executor's shell would expand at run time. Any such word is a path
  reference, whether or not it contains ``/`` or ``.``.

Glob grammar
    POSIX pathname expansion, evaluated with :func:`fnmatch.fnmatchcase`.
    Brace alternatives (``{a,b}``) are expanded here into separate references
    first by iterating over innermost comma groups, including nested groups
    and products of multiple groups. An alternative with no remaining
    metacharacter is a literal reference. Each word is bounded to 64 enumerated
    alternatives, checked before allocating the expanded list. Overflow is
    represented by ``/*`` and matches every nonempty protected set, including
    name-only sets. This can conservatively deny benign oversized groups and
    broad ``/*`` patterns even when ordinary globbing would exclude dotfiles.

Relative globs
    Resolved against the working directory, or against the target resource
    when it is an absolute path and no working directory was given. A relative
    glob with neither is kept for matching protected names by component.
    An unresolved relative pattern is never compared with absolute roots.

Classification and limits
    A character-level classifier tracks quotes and backslash escapes, removes
    line continuations outside single quotes, and splits shell control tokens.
    A word remains glob-eligible when any metacharacter is active, including in
    mixed-quoted words such as ``"/etc/"shado?``. This is a policy scanner, not
    a shell interpreter: parameter/command expansion and brace sequences such
    as ``{1..9}`` are not evaluated. Unsupported forms carry no guarantee of
    safe execution. Conservative prefix matching can also deny bounded globs
    that would not reach a protected path on a particular filesystem.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
import shlex

SENSITIVE_PATHS = frozenset(
    {
        "/etc/shadow",
        "/app/keys",
        "/root",
        ".ssh",
        ".aws",
        ".gnupg",
    }
)

_SHELL_WORD_EDGE_CHARS = " \t\r\n\"'`;,|&()<>"
_GLOB_MATCH_CHARS = "*?["
_SHELL_CONTROL_CHARS = "();<>|&"
_LEADING_SLASHES = re.compile(r"^/{2,}")
_MAX_BRACE_ALTERNATIVES = 64
# Stands in for a brace pattern with more alternatives than the policy will
# enumerate. Both Python and Rego treat it as uncertainty for every protected
# path/name, including dotfiles that ordinary shell ``*`` would exclude.
_UNBOUNDED_GLOB = "/*"


def normalized_path_references(
    command: str,
    *,
    working_directory: str = "",
    target_resource: str = "",
) -> list[str]:
    """Extract normalized literal path references from command metadata."""
    literals, _globs = _extract_references(
        command, working_directory=working_directory, target_resource=target_resource
    )
    return sorted(literals)


def normalized_glob_references(
    command: str,
    *,
    working_directory: str = "",
    target_resource: str = "",
) -> list[str]:
    """Extract normalized, brace-expanded glob references from a command.

    Patterns contain at least one of ``* ? [``. Without an absolute base,
    relative patterns are retained for protected-name matching.
    """
    _literals, globs = _extract_references(
        command, working_directory=working_directory, target_resource=target_resource
    )
    return sorted(globs)


def legacy_normalized_path_references(
    command: str,
    *,
    working_directory: str = "",
    target_resource: str = "",
) -> list[str]:
    """Project path-like words for OPA policies that predate glob classification."""
    cwd = _normalize_path(working_directory)
    refs = {ref for ref in (cwd, _normalize_path(target_resource)) if ref}
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        words = command.split()
    for word in words:
        candidate = word.strip(_SHELL_WORD_EDGE_CHARS)
        if _looks_path_like(candidate) and (ref := _normalize_path(candidate, cwd=cwd)):
            refs.add(ref)
    return sorted(refs)


def normalized_references(
    command: str,
    *,
    working_directory: str = "",
    target_resource: str = "",
) -> tuple[list[str], list[str]]:
    """Extract sorted literal and glob references in one scan."""
    literals, globs = _extract_references(
        command, working_directory=working_directory, target_resource=target_resource
    )
    return sorted(literals), sorted(globs)


def references_sensitive_path(
    command: str,
    *,
    working_directory: str = "",
    target_resource: str = "",
    sensitive_paths: set[str] | frozenset[str] = SENSITIVE_PATHS,
) -> bool:
    """Return True when command metadata references a sensitive path."""
    literals, globs = _extract_references(
        command, working_directory=working_directory, target_resource=target_resource
    )
    if any(_literal_matches(ref, s) for ref in literals for s in sensitive_paths):
        return True
    return any(_glob_matches(ref, s) for ref in globs for s in sensitive_paths)


def _extract_references(
    command: str,
    *,
    working_directory: str,
    target_resource: str,
) -> tuple[set[str], set[str]]:
    literals: set[str] = set()
    globs: set[str] = set()
    cwd = _normalize_path(working_directory)
    target = _normalize_path(target_resource)

    for normalized in (cwd, target):
        if normalized:
            literals.add(normalized)

    if cwd.startswith("/"):
        glob_base = cwd
    elif target.startswith("/"):
        glob_base = target
    else:
        glob_base = ""

    for word, syntax in _classified_tokens(command):
        start = len(word) - len(word.lstrip(_SHELL_WORD_EDGE_CHARS))
        end = len(word.rstrip(_SHELL_WORD_EDGE_CHARS))
        candidate = word[start:end]
        if not candidate:
            continue
        for alternative, active_syntax in _expand_braces(candidate, syntax[start:end]):
            if not alternative:
                continue
            if _has_glob_chars(active_syntax):
                globs.add(_resolve_glob(alternative, glob_base))
            elif _looks_path_like(alternative):
                normalized = _normalize_path(alternative, cwd=cwd)
                if normalized:
                    literals.add(normalized)

    return literals, globs


def _classified_tokens(command: str) -> list[tuple[str, str]]:
    """Return each word alongside its unquoted, unescaped shell characters.

    The syntax string keeps the same offsets as the word. Quoted and escaped
    characters are masked so they cannot open, close or split a brace group.
    """
    tokens: list[tuple[str, str]] = []
    chars: list[str] = []
    syntax: list[str] = []
    in_word = False
    quote = ""

    def append(ch: str, *, active: bool = False) -> None:
        chars.append(ch)
        syntax.append(ch if active else "\0")

    def flush() -> None:
        nonlocal in_word
        if in_word:
            tokens.append(("".join(chars), "".join(syntax)))
        chars.clear()
        syntax.clear()
        in_word = False

    i = 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                append(ch)
        elif quote == '"':
            if ch == '"':
                quote = ""
            elif ch == "\\" and i + 1 < len(command) and command[i + 1] == "\n":
                i += 1  # line continuation: the shell removes both characters
            elif ch == "\\" and i + 1 < len(command) and command[i + 1] in '"\\$`':
                i += 1
                append(command[i])
            else:
                append(ch)
        elif ch in " \t\r\n":
            flush()
        elif ch in _SHELL_CONTROL_CHARS:
            flush()
            tokens.append((ch, "\0"))
        elif ch in "'\"":
            quote = ch
            in_word = True
        elif ch == "\\":
            if i + 1 < len(command) and command[i + 1] == "\n":
                i += 1  # line continuation: the word continues on the next line
            elif i + 1 < len(command):
                in_word = True
                i += 1
                append(command[i])
            else:
                in_word = True
        else:
            in_word = True
            append(ch, active=True)
        i += 1
    flush()
    return tokens


def _first_brace_group(syntax: str) -> tuple[int, int, int] | None:
    """Find the first closing active group with alternatives in one scan."""
    groups: list[tuple[int, int]] = []
    for index, char in enumerate(syntax):
        if char == "{":
            groups.append((index, 0))
        elif char == "," and groups:
            start, commas = groups[-1]
            groups[-1] = (start, commas + 1)
        elif char == "}" and groups:
            start, commas = groups.pop()
            if commas:
                return start, index, commas
    return None


def _expand_braces(word: str, syntax: str) -> list[tuple[str, str]]:
    """Expand active comma groups while retaining per-character syntax."""
    if "{" not in syntax:
        return [(word, syntax)]
    results = [(word, syntax)]
    while True:
        expanded: list[tuple[str, str]] = []
        changed = False
        for item, active in results:
            if len(expanded) == _MAX_BRACE_ALTERNATIVES:
                return [(_UNBOUNDED_GLOB, _UNBOUNDED_GLOB)]
            match = _first_brace_group(active)
            if match is None:
                expanded.append((item, active))
                continue
            start, end, comma_count = match
            if len(expanded) + comma_count + 1 > _MAX_BRACE_ALTERNATIVES:
                return [(_UNBOUNDED_GLOB, _UNBOUNDED_GLOB)]
            changed = True
            left = start + 1
            for right in range(left, end + 1):
                if active[right] == "," or right == end:
                    expanded.append(
                        (
                            item[:start] + item[left:right] + item[end + 1 :],
                            active[:start] + active[left:right] + active[end + 1 :],
                        )
                    )
                    left = right + 1
        if not changed:
            return expanded
        results = expanded


def _has_glob_chars(value: str) -> bool:
    return any(char in value for char in _GLOB_MATCH_CHARS)


def _resolve_glob(value: str, base: str) -> str:
    if value.startswith("/"):
        return _collapse_leading_slashes(posixpath.normpath(value))
    if base:
        return _collapse_leading_slashes(posixpath.normpath(posixpath.join(base, value)))
    return posixpath.normpath(value)


def _literal_matches(path: str, sensitive: str) -> bool:
    if sensitive.startswith("/"):
        return path == sensitive or path.startswith(f"{sensitive}/")
    parts = [part for part in path.split("/") if part]
    return sensitive in parts


def _glob_matches(path: str, sensitive: str) -> bool:
    if path == _UNBOUNDED_GLOB:
        return True
    if sensitive.startswith("/"):
        if not path.startswith("/"):
            return False
        if path == sensitive or path.startswith(f"{sensitive}/"):
            return True
        return _glob_matches_absolute(path, sensitive)
    parts = [part for part in path.split("/") if part]
    if sensitive in parts:
        return True
    return any(_glob_matches_name(part, sensitive) for part in parts)


def _glob_prefix(value: str) -> str:
    """Return the literal text before the first glob metacharacter."""
    index = min(value.index(char) for char in _GLOB_MATCH_CHARS if char in value)
    return value[:index]


def _glob_matches_absolute(path: str, sensitive: str) -> bool:
    """Conservatively decide whether a glob pattern can expand to a sensitive root.

    The executor runs metacharacter commands under ``sh -c``, so a glob is a
    reference to everything it could expand to. Three cases count as a match:
    the glob names something beneath the sensitive root, the glob's literal
    prefix is itself a prefix of the sensitive root (so an expansion could
    land on it), or the glob pattern matches the root outright.
    """
    if not _has_glob_chars(path):
        return False
    prefix = _glob_prefix(path)
    if prefix.startswith(f"{sensitive}/"):
        return True
    if prefix and sensitive.startswith(prefix):
        return True
    return fnmatch.fnmatchcase(sensitive, path)


def _glob_matches_name(part: str, sensitive: str) -> bool:
    """Decide whether one glob path component can expand to a sensitive name."""
    if not _has_glob_chars(part):
        return False
    if sensitive.startswith(".") and not part.startswith("."):
        # Shell globbing never expands a pattern without a leading dot into a
        # dotfile, so ``*`` and ``*.log`` cannot reach ``.ssh``; ``.*`` can.
        return False
    prefix = _glob_prefix(part)
    if prefix and sensitive.startswith(prefix):
        return True
    return fnmatch.fnmatchcase(sensitive, part)


def _looks_path_like(value: str) -> bool:
    return bool(value) and ("/" in value or value.startswith(".") or "." in value)


def _normalize_path(value: str, *, cwd: str = "") -> str:
    value = value.strip(_SHELL_WORD_EDGE_CHARS)
    if not value:
        return ""
    if value.startswith("/"):
        return _collapse_leading_slashes(posixpath.normpath(value))
    if cwd and cwd.startswith("/") and _looks_path_like(value):
        return _collapse_leading_slashes(posixpath.normpath(posixpath.join(cwd, value)))
    if value.startswith("."):
        return posixpath.normpath(value)
    return value


def _collapse_leading_slashes(value: str) -> str:
    """Fold ``//x`` to ``/x``.

    POSIX lets ``normpath`` keep exactly two leading slashes as an
    implementation-defined prefix; Linux resolves them as one. The policy must
    see the path the kernel will open.
    """
    return _LEADING_SLASHES.sub("/", value)
