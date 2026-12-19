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
    alternatives, checked before allocating the expanded list. The original
    word is also checked because some shells treat braces as ordinary text.
    Overflow is represented by ``/*`` and matches every nonempty protected
    set, including name-only sets. This can conservatively deny oversized groups and
    broad ``/*`` patterns even when ordinary globbing would exclude dotfiles.
    A parent traversal that would cancel a glob component is also represented
    by ``/*``. Its destination depends on runtime expansion and filesystem state.

Relative globs
    Resolved against the working directory, or against the target resource
    when it is an absolute path and no working directory was given. A relative
    glob with neither is kept for matching protected names by component.
    An unresolved relative pattern is never compared with absolute roots.

Classification and limits
    A character-level classifier tracks quotes and backslash escapes, removes
    line continuations outside single quotes, skips comments in shell mode at word
    boundaries, and splits shell control tokens.
    A word remains glob-eligible when any metacharacter is active, including in
    mixed-quoted words such as ``"/etc/"shado?``. This is a policy scanner, not
    a shell interpreter: parameter/command expansion and brace sequences such
    as ``{1..9}`` are not evaluated. Unsupported forms carry no guarantee of
    safe execution. Conservative prefix matching can also deny bounded globs
    that would not reach a protected path on a particular filesystem.
    Each of the two OPA projections has the same fixed budget, including
    the base path prepended to each reference. Total normalization work per
    request is bounded by twice that budget.
"""

from __future__ import annotations

import fnmatch
import glob
import posixpath
import re
import shlex

from nomos_runtime.shell import command_needs_shell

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
_LITERAL_GLOB_MARKERS = ("[*]", "[?]", "[[]", "[-", "[!-")
_SHELL_CONTROL_CHARS = "();<>|&"
_LEADING_SLASHES = re.compile(r"^/{2,}")
_MAX_BRACE_ALTERNATIVES = 64
_MAX_PATH_INPUT_CHARS = 64 * 1024
_MAX_PATH_WORK_CHARS = 256 * 1024
_MAX_PATH_REFERENCES = 1024
# Stands in for brace overflow or a parent traversal across a glob component.
# Both Python and Rego treat it as uncertainty for every protected
# path/name, including dotfiles that ordinary shell ``*`` would exclude.
_UNBOUNDED_GLOB = "/*"


class PathNormalizationLimitError(ValueError):
    """An intent's path references cannot be reviewed within the safety budget."""


class _PathBudget:
    def __init__(self, command: str, working_directory: str, target_resource: str):
        if len(command) + len(working_directory) + len(target_resource) > _MAX_PATH_INPUT_CHARS:
            raise PathNormalizationLimitError("Path normalization input exceeds its limit")
        self._remaining_work = _MAX_PATH_WORK_CHARS
        self._remaining_refs = _MAX_PATH_REFERENCES

    def spend(self, chars: int) -> None:
        self._remaining_work -= chars
        if self._remaining_work < 0:
            raise PathNormalizationLimitError("Path normalization work exceeds its limit")

    def reference(self, value: str, base: str = "") -> None:
        # Charge each attempt, even when normalization or deduplication shrinks the output.
        self._remaining_refs -= 1
        if self._remaining_refs < 0:
            raise PathNormalizationLimitError("Path reference count exceeds its limit")
        self.spend(len(value) + (len(base) + 1 if base and not value.startswith("/") else 0))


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


def _legacy_normalized_path_references(
    command: str,
    working_directory: str,
    target_resource: str,
) -> list[str]:
    """Project path-like words for OPA policies that predate glob classification."""
    budget = _PathBudget(command, working_directory, target_resource)
    cwd, target = _normalize_metadata(working_directory, target_resource, budget)
    refs = {ref for ref in (cwd, target) if ref}
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        words = command.split()
    for word in words:
        candidate = word.strip(_SHELL_WORD_EDGE_CHARS)
        if _looks_path_like(candidate):
            budget.reference(candidate, cwd if cwd.startswith("/") else "")
            if ref := _normalize_path(candidate, cwd=cwd):
                refs.add(ref)
    return sorted(refs)


def opa_path_references(
    command: str, *, working_directory: str = "", target_resource: str = "", is_shell: bool = True
) -> tuple[list[str], list[str], list[str]]:
    """Bound the classified and legacy passes independently during policy upgrades."""
    legacy = _legacy_normalized_path_references(command, working_directory, target_resource)
    if not is_shell:
        # Typed commands retain the original path metadata without shell expansion.
        return legacy, legacy.copy(), []
    literals, globs = _extract_references(
        command, working_directory=working_directory, target_resource=target_resource
    )
    return legacy, sorted(literals), sorted(globs)


def references_sensitive_path(
    command: str,
    *,
    working_directory: str = "",
    target_resource: str = "",
    is_shell: bool = True,
    sensitive_paths: set[str] | frozenset[str] = SENSITIVE_PATHS,
) -> bool:
    """Return True when command metadata might reference a sensitive path."""
    if not sensitive_paths:
        return False
    try:
        if not is_shell:
            refs = _legacy_normalized_path_references(command, working_directory, target_resource)
            return any(_literal_matches(ref, s) for ref in refs for s in sensitive_paths)
        literals, globs = _extract_references(
            command, working_directory=working_directory, target_resource=target_resource
        )
    except PathNormalizationLimitError:
        # The Chairman cannot rule out protected-path access after an incomplete scan.
        return True
    if any(_literal_matches(ref, s) for ref in literals for s in sensitive_paths):
        return True
    return any(_glob_matches(ref, s) for ref in globs for s in sensitive_paths)


def _extract_references(
    command: str,
    *,
    working_directory: str,
    target_resource: str,
) -> tuple[set[str], set[str]]:
    budget = _PathBudget(command, working_directory, target_resource)
    cwd, target = _normalize_metadata(working_directory, target_resource, budget)
    literals = {ref for ref in (cwd, target) if ref}
    globs: set[str] = set()

    if cwd.startswith("/"):
        glob_base = cwd
    elif target.startswith("/"):
        glob_base = target
    else:
        glob_base = ""

    # Escape once and charge the encoded length each time we prepend the base.
    glob_base = glob.escape(glob_base)
    for word, syntax in _classified_tokens(command):
        start = len(word) - len(word.lstrip(_SHELL_WORD_EDGE_CHARS))
        end = len(word.rstrip(_SHELL_WORD_EDGE_CHARS))
        candidate = word[start:end]
        if not candidate:
            continue
        original = (candidate, syntax[start:end])
        alternatives = _expand_braces(*original, budget=budget)
        if alternatives != [original]:
            # A shell that leaves braces literal can still access the original path.
            alternatives.append(original)
        for alternative, active_syntax in alternatives:
            if _has_glob_chars(active_syntax):
                pattern = _glob_pattern(alternative, active_syntax)
                budget.reference(pattern, glob_base)
                globs.add(_resolve_glob(pattern, glob_base))
            elif _looks_path_like(alternative):
                budget.reference(alternative, cwd if cwd.startswith("/") else "")
                normalized = _normalize_path(alternative, cwd=cwd)
                if normalized:
                    literals.add(normalized)

    return literals, globs


def _normalize_metadata(
    working_directory: str, target_resource: str, budget: _PathBudget
) -> tuple[str, str]:
    for value in (working_directory, target_resource):
        if value:
            budget.reference(value)
    return _normalize_path(working_directory), _normalize_path(target_resource)


def _classified_tokens(command: str) -> list[tuple[str, str]]:
    """Return each word alongside its unquoted, unescaped shell characters.

    The syntax string keeps the same offsets as the word. Quoted and escaped
    characters are masked so they cannot open, close or split a brace group.
    """
    if not command_needs_shell(command):
        return [(word, word) for word in shlex.split(command)]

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
        elif ch == "#" and not in_word:
            # Shell comments have no quoting syntax and end at the physical newline.
            i = command.find("\n", i + 1)
            if i == -1:
                break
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


def _expand_braces(
    word: str, syntax: str, *, budget: _PathBudget | None = None
) -> list[tuple[str, str]]:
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
            if budget is not None:
                budget.spend(len(active))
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
                    if budget is not None:
                        budget.spend(len(item) - (end - start + 1) + (right - left))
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


def _glob_pattern(word: str, syntax: str) -> str:
    """Encode literal wildcard characters for both fnmatch and OPA."""
    if word == syntax and "[" not in word:
        return word
    parts = []
    last_close = syntax.rfind("]")
    i = 0
    while i < len(word):
        if syntax[i] == "[" and i < last_close:
            # An initial closing bracket is a member, including after negation.
            start = i + 1 + (syntax[i + 1 : i + 2] in ("!", "^"))
            end = syntax.find("]", start + 1)
            if end == -1:
                parts.append("[")
                i += 1
                continue
            members = word[start:end]
            active = syntax[start:end]
            literal_hyphen = members.count("-") != active.count("-")
            if (
                "]" in members
                or (members.startswith(("!", "^")) and start == i + 1)
                or (literal_hyphen and "-" in active)
                or (members.startswith("-") and "-" in active[1:])
            ):
                # Literal delimiters can become negation or close the class early.
                # OPA also cannot combine a range and a list in one class.
                parts.append("?")
            elif literal_hyphen:
                # A hyphen is literal as the first member, after any negation.
                parts.append(word[i:start] + "-" + members.replace("-", "") + "]")
            else:
                parts.append(word[i : end + 1])
            i = end + 1
            continue
        parts.append(glob.escape(word[i]) if syntax[i] == "\0" else word[i])
        i += 1
    pattern = "".join(parts)
    if "[:" not in pattern and not any(escape in pattern for escape in _LITERAL_GLOB_MARKERS):
        return pattern
    # Locale classes and dialect-specific syntax cannot be matched identically
    # by Python and OPA. Widen only the affected component, keeping the known
    # prefix and the other components (including literal wildcard constraints).
    components = pattern.split("/")
    for i, part in enumerate(components):
        if any(mark in part for mark in ("[:", "[.", "[=", "[^", "\\", "{", "}")):
            prefix = re.match(r"(?:\[\*\]|\[\?\]|\[\[\]|[^\\{}\[])*", part)
            assert prefix is not None
            components[i] = prefix.group() + "*"
    return "/".join(components)


def _resolve_glob(value: str, base: str) -> str:
    # A parent of a matched component is resolved by the executor after
    # expansion. Lexical cancellation could erase the only wildcard and
    # present a concrete destination we never observed.
    if ".." in value:
        parents: list[str] = []
        for component in value.split("/"):
            if component in ("", "."):
                continue
            if component == ".." and parents and parents[-1] != "..":
                if _has_glob_chars(parents.pop()):
                    return _UNBOUNDED_GLOB
            else:
                parents.append(component)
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
    if any(escape in path for escape in _LITERAL_GLOB_MARKERS):
        # A text prefix can stop at an encoded literal wildcard, or before one.
        # Match complete components, including a protected ancestor or descendant.
        parts = path.split("/")
        if sensitive.startswith("/"):
            if not path.startswith("/"):
                return False
            return all(
                fnmatch.fnmatchcase(name, pattern)
                for name, pattern in zip(sensitive.split("/"), parts, strict=False)
            )
        return any(
            (not sensitive.startswith(".") or part.startswith("."))
            and fnmatch.fnmatchcase(sensitive, part)
            for part in parts
        )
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
