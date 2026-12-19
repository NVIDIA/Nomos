# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import shutil
import subprocess

import pytest

from nomos.level_0.types import Intent
from nomos.level_1.policy.paths import references_sensitive_path
from nomos.opa import build_intent_filter_input
from tests.opa_test_support import evaluate_policy_input


def test_default_opa_policy_rego_tests_pass():
    opa = shutil.which("opa")
    if opa is None:
        pytest.skip("opa binary is not installed")

    result = subprocess.run(
        [opa, "test", "policies", "--fail-on-empty"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("matcher", ["python", "opa"])
@pytest.mark.parametrize(
    ("word", "selected", "directory", "base"),
    [
        ("['!'a]1", "a1", "reports", "working_directory"),
        (r"[\!a]1", "a1", "reports", "working_directory"),
        (r"[a\]]1", "]1", "reports", "working_directory"),
        ("[[:digit:]]x", "1x", "reports", "working_directory"),
        ("r*", "report", "reports[1]", "working_directory"),
        ("r*", "report", "reports[1]", "target_resource"),
    ],
)
def test_shell_selection_survives_policy_projection(
    tmp_path, matcher, word, selected, directory, base
):
    cwd = tmp_path / directory
    cwd.mkdir()
    (cwd / selected).touch()
    sibling = tmp_path / "reports1" / selected
    sibling.parent.mkdir()
    sibling.touch()
    command = f"/usr/bin/printf '%s' {word}"
    assert subprocess.check_output(["sh", "-c", command], cwd=cwd, text=True) == selected

    metadata = {base: str(cwd)}
    intent = Intent.create(
        agent_id="agent-opa",
        description="Select a report by pattern",
        command=command,
        target_resource=metadata.get("target_resource", "reports"),
        working_directory=metadata.get("working_directory", ""),
    )
    document = build_intent_filter_input(intent, request_type="authorize", authenticated=True)
    for path, expected in ((selected, True), (str(cwd / selected), True), (str(sibling), False)):
        if matcher == "python":
            assert (
                references_sensitive_path(command, **metadata, sensitive_paths={path}) is expected
            )
        else:
            decision = evaluate_policy_input(document, sensitive_path=path)
            assert decision["allow"] is (not expected)


def test_typed_sql_count_is_allowed_by_bundled_policy():
    intent = Intent.create(
        agent_id="agent-opa",
        description="Count the reports",
        command="SELECT COUNT(*) FROM reports",
        command_type="sql",
        target_resource="reports",
        working_directory="/",
    )
    document = build_intent_filter_input(intent, request_type="authorize", authenticated=True)
    assert evaluate_policy_input(document)["allow"] is True
