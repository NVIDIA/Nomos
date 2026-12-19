# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from nomos.level_1.policy import paths
from nomos.level_1.policy.paths import (
    PathNormalizationLimitError,
    normalized_glob_references,
    normalized_path_references,
    opa_path_references,
    references_sensitive_path,
)


def test_normalizes_duplicate_and_dot_segments() -> None:
    refs = normalized_path_references("/bin/cat /app//keys/./council.pub")

    assert "/app/keys/council.pub" in refs


def test_resolves_relative_command_paths_against_working_directory() -> None:
    refs = normalized_path_references(
        "/bin/cat council.key",
        working_directory="/app/./keys",
    )

    assert "/app/keys" in refs
    assert "/app/keys/council.key" in refs


def test_detects_sensitive_path_references() -> None:
    assert references_sensitive_path("/bin/cat /app//keys/council.key")
    assert references_sensitive_path("/bin/cat council.key", working_directory="/app/./keys")


def test_typed_paths_remain_literal_in_both_policy_checks() -> None:
    command = "inspect /reports/*.txt"
    legacy, literals, globs = opa_path_references(command, is_shell=False)
    assert legacy == literals == ["/reports/*.txt"]
    assert globs == []
    assert references_sensitive_path(command, is_shell=False, sensitive_paths={"/reports"})
    protected = {"/reports/private.txt"}
    assert not references_sensitive_path(command, is_shell=False, sensitive_paths=protected)
    assert references_sensitive_path(command, is_shell=True, sensitive_paths=protected)


def test_double_slash_prefix_matches_sensitive() -> None:
    # POSIX lets normpath keep exactly two leading slashes; the kernel resolves
    # //app/keys as /app/keys, so the deny list must see it the same way.
    assert references_sensitive_path("/bin/cat //app/keys/council.key")
    assert references_sensitive_path("/bin/cat ///etc/shadow")
    assert "/app/keys/council.key" in normalized_path_references("/bin/cat //app/keys/council.key")
    assert references_sensitive_path("/bin/cat council.key", working_directory="//app/keys")


def test_glob_token_matches_sensitive_prefix() -> None:
    # The executor runs metacharacter commands under sh -c, so a glob that can
    # expand to a sensitive path must count as a reference to it.
    assert references_sensitive_path("/bin/cat /etc/shado?")
    assert references_sensitive_path("/bin/ls /app/ke*")
    assert references_sensitive_path("/bin/cat /app/keys/*")
    assert references_sensitive_path("/bin/ls /root/.ss*")
    assert references_sensitive_path("/bin/cat /e*/shadow")


def test_glob_token_outside_sensitive_roots_is_allowed() -> None:
    assert not references_sensitive_path("/bin/ls /tmp/*")
    assert not references_sensitive_path("/bin/ls /var/log/*.log")
    assert not references_sensitive_path("/bin/ls /home/user/*")


def test_bare_relative_glob_resolves_against_working_directory() -> None:
    # `shado?` under /etc expands to /etc/shadow; the word has no slash or dot,
    # so it must be extracted on the strength of its metacharacter alone.
    assert references_sensitive_path("/bin/cat shado?", working_directory="/etc")
    assert references_sensitive_path("/bin/grep -r . ke*", working_directory="/app")
    globs = normalized_glob_references("/bin/cat shado?", working_directory="/etc")
    assert globs == ["/etc/shado?"]
    assert not references_sensitive_path("/bin/ls *.log", working_directory="/tmp/work")


def test_relative_glob_falls_back_to_absolute_target_resource() -> None:
    assert references_sensitive_path("/bin/cat shado?", target_resource="/etc")
    assert normalized_glob_references("/bin/ls *", target_resource="/etc") == ["/etc/*"]


@pytest.mark.parametrize("pattern", ["*", "*/report", "?reports/archive", "../*"])
def test_unresolved_relative_glob_does_not_match_an_absolute_root(pattern: str) -> None:
    assert normalized_glob_references(pattern) == [pattern]
    assert not references_sensitive_path(pattern, sensitive_paths={"/reports/archive"})


def test_quoted_and_escaped_metacharacters_are_literal() -> None:
    assert not references_sensitive_path("/bin/grep '.*' README.md", working_directory="/tmp")
    assert not references_sensitive_path('/bin/echo "/etc/shado?"', working_directory="/tmp")
    assert not references_sensitive_path("/bin/echo '.ss*'", working_directory="/tmp")
    assert not references_sensitive_path("/bin/echo /etc/shado\\?", working_directory="/tmp")
    literals = normalized_path_references("/bin/grep '.*' README.md", working_directory="/tmp")
    assert normalized_glob_references("/bin/grep '.*' README.md", working_directory="/tmp") == []
    assert "/tmp/.*" in literals


def test_partially_quoted_words_keep_active_metacharacters() -> None:
    """Quoting applies per character: an unquoted ``?`` still expands even when
    another part of the same word is quoted or escaped."""
    for command in (
        '/bin/cat "/etc/"shado?',
        "/bin/cat /etc/sha\\do?",
        '/bin/cat /etc/"shado"?',
    ):
        assert references_sensitive_path(command, working_directory="/tmp"), command
        assert normalized_glob_references(command, working_directory="/tmp") == ["/etc/shado?"], (
            command
        )


def test_mixed_quoting_in_one_word_does_not_disable_other_words() -> None:
    command = '/bin/echo "hello"world; /bin/cat /etc/shado?'
    assert references_sensitive_path(command, working_directory="/tmp")
    assert normalized_glob_references(command, working_directory="/tmp") == ["/etc/shado?"]
    relative = '/bin/echo "hello"world; /bin/cat shado?'
    assert references_sensitive_path(relative, working_directory="/etc", target_resource="/etc")
    assert normalized_glob_references(relative, working_directory="/etc") == ["/etc/shado?"]


def test_comment_arguments_follow_the_executor_mode():
    plain = "list # /workspace/report.txt"
    assert "/workspace/report.txt" in normalized_path_references(plain)
    assert references_sensitive_path(plain, sensitive_paths={"/workspace/report.txt"})
    assert "/workspace/report.txt" in opa_path_references(plain)[1]

    shell = 'list "notes" # /workspace/report.txt'
    assert "/workspace/report.txt" not in normalized_path_references(shell)
    assert not references_sensitive_path(shell, sensitive_paths={"/workspace/report.txt"})


@pytest.mark.parametrize(
    ("word", "selected", "unrelated", "projected"),
    [
        ("report[a'-'z]", "report-", "reportb", "report[-az]"),
        (r"report[a\-z]", "reportz", "reportb", "report[-az]"),
        ('report[!a"-"z]', "reportb", "report-", "report[!-az]"),
        ("report'*'?", "report*1", "reportA1", "report[*]?"),
        (r"report\?*", "report?1", "reportA1", "report[?]*"),
        ("report?'*'", "report1*", "report1A", "report?[*]"),
        ("report'['?", "report[1", "reportA1", "report[[]?"),
        ("report'?'[[:digit:]]", "report?1", "reportA1", "report[?]*"),
    ],
)
def test_literal_wildcards_in_active_globs_match_only_intended_files(
    tmp_path, word, selected, unrelated, projected
):
    import subprocess

    for name in (selected, unrelated):
        (tmp_path / name).touch()
    command = f"printf '%s' {word}"
    assert subprocess.check_output(["sh", "-c", command], cwd=tmp_path, text=True) == selected
    assert opa_path_references(command, working_directory=str(tmp_path))[2] == [
        str(tmp_path / projected)
    ]
    for name, expected in ((selected, True), (unrelated, False)):
        for protected in (name, str(tmp_path / name)):
            assert (
                references_sensitive_path(
                    command, working_directory=str(tmp_path), sensitive_paths={protected}
                )
                is expected
            )


@pytest.mark.parametrize("word", ["report[a-z'-']", "report[-a-z]"])
def test_hyphen_with_range_keeps_possible_matches(word):
    for name in ("report-", "reportb"):
        assert references_sensitive_path(word, sensitive_paths={name})


def test_line_continuation_does_not_split_a_pattern() -> None:
    """The shell removes backslash-newline before expansion, so a sensitive
    pattern split across lines must resolve as one pattern."""
    assert references_sensitive_path("/bin/grep -r . /app/k\\\ne*", working_directory="/tmp")
    assert normalized_glob_references("/bin/grep -r . /app/k\\\ne*", working_directory="/tmp") == [
        "/app/ke*"
    ]
    assert references_sensitive_path("/bin/cat /etc/sha\\\ndo?", working_directory="/tmp")
    # Inside double quotes the continuation is removed too; the quoted ``?``
    # stays literal, so the word is a literal reference rather than a glob.
    assert "/etc/shado?" in normalized_path_references('/bin/cat "/etc/sha\\\ndo?"')
    assert "/etc/shadow" in normalized_path_references('/bin/cat "/etc/sha\\\ndow"')
    # Inside single quotes the backslash and the newline are both literal.
    assert not references_sensitive_path("/bin/cat '/etc/sha\\\ndo?'", working_directory="/tmp")


def test_brace_overflow_fails_closed() -> None:
    """More alternatives than the policy enumerates must not drop a sensitive one."""
    alternatives = ",".join(f"a{i}" for i in range(65)) + ",/etc/shadow"
    command = f"/bin/cat {{{alternatives}}}"
    assert references_sensitive_path(command, working_directory="/tmp")
    assert normalized_glob_references(command, working_directory="/tmp") == ["/*"]
    # Just under the bound still enumerates and matches the real alternative.
    bounded = ",".join(f"a{i}" for i in range(62)) + ",/etc/shadow"
    assert "/etc/shadow" in normalized_path_references(f"/bin/cat {{{bounded}}}")


def test_brace_alternatives_expand_before_matching() -> None:
    assert references_sensitive_path("/bin/ls {x,/etc/shadow}")
    assert references_sensitive_path("/bin/ls {/,x}etc/shadow")
    assert "/etc/shadow" in normalized_path_references("/bin/ls {x,/etc/shadow}")
    literals = normalized_path_references("/bin/echo /tmp/a{b,c}")
    assert literals == ["/bin/echo", "/tmp/ab", "/tmp/ac", "/tmp/a{b,c}"]
    assert normalized_glob_references("/bin/ls /tmp/{a,b}*") == [
        "/tmp/a*",
        "/tmp/b*",
        "/tmp/{a,b}*",
    ]


def test_glob_references_are_absolute_and_separate_from_literals() -> None:
    literals = normalized_path_references("/bin/ls /tmp/* ./notes.txt", working_directory="/work")
    globs = normalized_glob_references("/bin/ls /tmp/* ./notes.txt", working_directory="/work")

    assert literals == ["/bin/ls", "/work", "/work/notes.txt"]
    assert globs == ["/tmp/*"]


# One row per case from the PR #99 correctness review. `cwd` is passed as
# working_directory; target_resource is empty throughout.
_MATRIX = [
    ("/bin/cat //app/keys/council.key", "", True),
    ("/bin/cat ///etc/shadow", "", True),
    ("/bin/cat council.key", "//app/keys", True),
    ("/bin/cat ../keys/council.key", "//app/workspace", True),
    ("/bin/ls /tmp/*", "", False),
    ("/bin/ls /var/log/*.log", "", False),
    ("/bin/ls /home/user/*", "", False),
    ("/bin/cat /etc/shado?", "", True),
    ("/bin/ls /app/ke*", "", True),
    ("/bin/cat /app/keys/*", "", True),
    ("/bin/ls /root/.ss*", "", True),
    ("/bin/cat /e*/shadow", "", True),
    ("/bin/ls ./*", "", False),
    ("/bin/ls ./*", "/tmp", False),
    ("/bin/ls *", "/app", True),
    ("/bin/ls ke*", "/app", True),
    ("/bin/ls shado?", "/etc", True),
    ("/bin/ls .ss*", "/tmp", True),
    ("/bin/ls *.log", "/tmp", False),
    ("/bin/ls ./ke*", "/app", True),
    ('/bin/echo "/etc/shado?"', "/tmp", False),
    ("/bin/grep '.*' README.md", "/tmp", False),
    ("/bin/echo '.ss*'", "/tmp", False),
    ("/bin/echo /etc/shado\\?", "/tmp", False),
    ("/bin/cat ../etc/shadow", "//tmp", True),
    ("/bin/cat file.txt", "//tmp", False),
    ("/bin/cat /tmp/file.txt", "//tmp", False),
    ("/bin/ls {x,/etc/shadow}", "", True),
    ("/bin/ls /[e]tc/shadow", "", True),
    ("/bin/ls /[!x]tc/shadow", "", True),
    ("/bin/ls /[^x]tc/shadow", "", True),
    ("/bin/cat ./{keys,foo}/council.key", "/app", True),
    ("/bin/echo /tmp/a{b,c}", "", False),
    ("/bin/cat shadow", "//etc", False),
    ("/bin/cat ./shadow", "//etc", True),
    ("/bin/ls ./../*", "", False),
    ("/bin/ls {/,x}etc/shadow", "", True),
    ("/bin/ls {.ssh,x}", "", True),
    ("/bin/ls */shadow", "", False),
    ("/bin/ls ?etc/shadow", "", False),
    ("/bin/ls ./[!x]tc/shadow", "", False),
    ("/bin/ls ./{/etc/shadow,x}", "", False),
]


@pytest.mark.parametrize(("command", "cwd", "expected"), _MATRIX)
def test_review_matrix(command: str, cwd: str, expected: bool) -> None:
    assert references_sensitive_path(command, working_directory=cwd) is expected


@pytest.mark.parametrize("container", [set, frozenset])
@pytest.mark.parametrize(
    "protected", [{"/etc/shadow"}, {".ssh"}, {"secret"}, {"/etc/shadow", ".ssh"}]
)
@pytest.mark.parametrize("count", [65, 66])
def test_brace_overflow_protects_custom_sets(container, protected, count) -> None:
    alternatives = ",".join([*(f"safe{i}" for i in range(count - 1)), ".ssh"])
    command = f"/bin/cat /tmp/{{{alternatives}}}"
    assert normalized_glob_references(command) == ["/*"]
    assert references_sensitive_path(command, sensitive_paths=container(protected))
    assert not references_sensitive_path(command, sensitive_paths=container())


def _expanded_text(pattern: str) -> list[str]:
    from nomos.level_1.policy.paths import _expand_braces

    return [word for word, _ in _expand_braces(pattern, pattern)]


def test_brace_exact_boundary_and_nested_cartesian_products() -> None:
    group = ",".join(f"safe{i}" for i in range(63)) + ",.ssh"
    command = f"/bin/cat /tmp/{{{group}}}"
    assert len(_expanded_text(f"/tmp/{{{group}}}")) == 64
    assert normalized_glob_references(command) == []
    assert references_sensitive_path(command, sensitive_paths={".ssh"})
    assert not references_sensitive_path(command, sensitive_paths={"/etc/shadow"})
    eight = ",".join(str(i) for i in range(8))
    assert len(_expanded_text(f"/tmp/{{{eight}}}{{{eight}}}")) == 64
    for pattern in (
        f"/tmp/{{{eight},8}}{{{eight}}}/suffix",
        f"/tmp/prefix{{outer,{{{group}}}}}/suffix",
    ):
        assert _expanded_text(pattern) == ["/*"]
        assert references_sensitive_path(f"/bin/cat {pattern}", sensitive_paths={".ssh"})
    assert _expanded_text("/tmp/{a,{b,c}}/suffix") == [
        "/tmp/a/suffix",
        "/tmp/b/suffix",
        "/tmp/a/suffix",
        "/tmp/c/suffix",
    ]


def test_oversized_brace_group_is_bounded_before_allocating_alternatives() -> None:
    import tracemalloc

    pattern = "/tmp/{" + ",".join(["x"] * 100_000) + "}"
    tracemalloc.start()
    try:
        assert _expanded_text(pattern) == ["/*"]
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # A scan/capture proportional to the input is fine; allocating a list of
    # every alternative before checking the limit is not.
    assert peak < len(pattern) * 4


def test_broad_glob_uncertainty_and_bounded_dotfile_controls() -> None:
    assert references_sensitive_path("/bin/ls /*", sensitive_paths={".ssh"})
    assert not references_sensitive_path("/bin/ls /tmp/*", sensitive_paths={".ssh"})
    assert not references_sensitive_path("/bin/ls /tmp/{a,b}*", sensitive_paths={".ssh"})
    assert not references_sensitive_path('/bin/echo "/tmp/{a,b}"', sensitive_paths={".ssh"})


def test_brace_group_preserves_literal_quoted_punctuation() -> None:
    from nomos.level_1.policy.paths import _classified_tokens, _expand_braces

    [(word, syntax)] = _classified_tokens("reports/{'draft,}'-v1,final}.txt")
    assert [item for item, _ in _expand_braces(word, syntax)] == [
        "reports/draft,}-v1.txt",
        "reports/final.txt",
    ]


def test_unclosed_braces_leave_the_word_literal() -> None:
    assert _expanded_text("reports/{a,b,c.txt") == ["reports/{a,b,c.txt"]


def test_baseless_glob_is_available_for_name_matching() -> None:
    assert normalized_glob_references("reports/archive.v1/*.json") == ["reports/archive.v1/*.json"]
    assert references_sensitive_path("reports/archive.v1/*.json", sensitive_paths={"archive.v1"})
    assert not references_sensitive_path(
        "reports/archive.v1/*.json", sensitive_paths={"/reports/archive.v1"}
    )


def test_preserves_literal_brace_directory_alongside_expansions() -> None:
    original = "/workspace/reports/{draft,final}"
    command = f"/bin/ls {original}/summary.txt"

    legacy, literals, _ = opa_path_references(command)

    assert f"{original}/summary.txt" in legacy
    assert f"{original}/summary.txt" in literals
    assert "/workspace/reports/final/summary.txt" in literals
    assert references_sensitive_path(command, sensitive_paths={original})


def test_opa_compatibility_projection_has_its_own_bounded_budget(monkeypatch) -> None:
    monkeypatch.setattr(paths, "_MAX_PATH_WORK_CHARS", 100)
    command = "/bin/ls alpha.txt beta.txt"
    cwd = "/workspace/reports"

    assert "/workspace/reports/alpha.txt" in normalized_path_references(
        command, working_directory=cwd
    )
    legacy, literals, _ = opa_path_references(command, working_directory=cwd)
    assert legacy == literals
    assert "/workspace/reports/beta.txt" in legacy

    with pytest.raises(PathNormalizationLimitError):
        opa_path_references(command + " charlie.txt delta.txt", working_directory=cwd)


def test_reference_budget_counts_repeated_values_before_deduplication(monkeypatch) -> None:
    monkeypatch.setattr(paths, "_MAX_PATH_REFERENCES", 3)
    command = "/bin/ls reports.txt reports.txt reports.txt"

    with pytest.raises(PathNormalizationLimitError):
        opa_path_references(command)
    assert references_sensitive_path(command, sensitive_paths={"/workspace/reports"})


def test_input_budget_counts_path_metadata_as_well_as_command(monkeypatch) -> None:
    monkeypatch.setattr(paths, "_MAX_PATH_INPUT_CHARS", 21)
    command = "/bin/ls report.txt"

    assert normalized_path_references(command)
    with pytest.raises(PathNormalizationLimitError):
        opa_path_references(command, working_directory="/workspace")


def test_brace_expansion_counts_against_reference_work_budget(monkeypatch) -> None:
    monkeypatch.setattr(paths, "_MAX_PATH_WORK_CHARS", 43)

    assert normalized_path_references("/bin/ls /reports/summary.txt")
    with pytest.raises(PathNormalizationLimitError):
        normalized_path_references("/bin/ls /reports/{draft,final}.txt")


def test_glob_in_ancestor_component_can_reference_protected_descendant() -> None:
    protected = {"/reports/quarterly"}
    assert references_sensitive_path("list /rep*/quarterly/summary.txt", sensitive_paths=protected)
    assert not references_sensitive_path(
        "list /pub*/quarterly/summary.txt", sensitive_paths=protected
    )


def test_parent_traversal_preserves_glob_uncertainty() -> None:
    assert normalized_glob_references("list /fixture/reports*/../index.txt") == ["/*"]
    assert normalized_glob_references("list /fixture/reports*/draft/../index.txt") == [
        "/fixture/reports*/index.txt"
    ]


@pytest.mark.parametrize(
    ("source", "words"),
    [
        ("list # a reader's note\nnext item", ["list", "next", "item"]),
        ("list # trailing annotation", ["list", "#", "trailing", "annotation"]),
        ("list;# annotation\nnext", ["list", ";", "next"]),
        (r'list "#quoted" name#part \#escaped', ["list", "#quoted", "name#part", "#escaped"]),
    ],
)
def test_classifier_skips_only_shell_comments_at_word_boundaries(source, words):
    assert [word for word, _ in paths._classified_tokens(source)] == words
