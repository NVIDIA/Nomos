# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify policy-only chart upgrades change OPA's pod template."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "deploy/kubernetes/nomos"


def render(chart: Path, *args: str) -> list[dict]:
    """Render the real chart without installing it or contacting Kubernetes."""
    binary = shutil.which("helm")
    if binary is None:
        pytest.skip("Helm is not installed")
    result = subprocess.run(
        [
            binary,
            "template",
            "nomos",
            str(chart),
            "-f",
            str(ROOT / "tests/fixtures/helm-render-values.yaml"),
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return [document for document in yaml.safe_load_all(result.stdout) if document]


def opa_template(documents: list[dict]) -> dict:
    """Select OPA's pod template rather than another component's checksum."""
    deployment = next(
        document
        for document in documents
        if document["kind"] == "Deployment" and document["metadata"]["name"] == "nomos-opa"
    )
    return deployment["spec"]["template"]


def test_policy_change_and_rollback_change_only_the_expected_checksum(tmp_path: Path) -> None:
    """A policy-only upgrade triggers replacement; restoring it restores the digest."""
    chart = tmp_path / "nomos"
    shutil.copytree(CHART, chart)
    before = render(chart)
    original = opa_template(before)["metadata"]["annotations"]["checksum/opa-policy"]
    assert len(original) == 64
    assert opa_template(render(chart))["metadata"]["annotations"]["checksum/opa-policy"] == original
    policy = chart / "files/policies/intent_filter.rego"
    original_source = policy.read_text()
    policy.write_text(original_source + "\n# Policy-only rollout regression.\n")
    changed = render(chart)
    updated = opa_template(changed)["metadata"]["annotations"]["checksum/opa-policy"]
    assert updated != original
    config_before = next(d for d in before if d["metadata"]["name"] == "nomos-opa-policies")
    config_after = next(d for d in changed if d["metadata"]["name"] == "nomos-opa-policies")
    assert config_after["data"]["intent_filter.rego"] != config_before["data"]["intent_filter.rego"]
    assert opa_template(changed)["spec"] == opa_template(before)["spec"]
    policy.write_text(original_source)
    assert opa_template(render(chart))["metadata"]["annotations"]["checksum/opa-policy"] == original


def test_operator_annotations_cannot_override_policy_checksum() -> None:
    """Keep unrelated annotations while reserving the chart-owned rollout trigger."""
    original = opa_template(render(CHART))["metadata"]["annotations"]["checksum/opa-policy"]
    annotated = opa_template(
        render(
            CHART,
            "--set-json",
            'global.podAnnotations={"example.com/owner":"ops","checksum/opa-policy":"override"}',
        )
    )["metadata"]["annotations"]
    assert annotated == {"example.com/owner": "ops", "checksum/opa-policy": original}


def test_disabled_opa_has_no_deployment_or_policy_configmap() -> None:
    """The rollout annotation must not enable a deliberately disabled service."""
    documents = render(CHART, "--set", "opa.enabled=false")
    assert not any(
        d["kind"] in {"Deployment", "ConfigMap"}
        and d["metadata"]["name"] in {"nomos-opa", "nomos-opa-policies"}
        for d in documents
    )
