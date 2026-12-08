# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import re
import shutil
import subprocess

import pytest
import yaml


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


def test_helm_opa_checksum_is_reserved_while_custom_annotations_survive():
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm binary is not installed")
    rendered = subprocess.check_output(
        [
            helm,
            "template",
            "nomos",
            "deploy/kubernetes/nomos",
            "--show-only",
            "templates/opa.yaml",
            "--set-string",
            "global.podAnnotations.checksum/opa-policies=custom-value",
            "--set-string",
            "global.podAnnotations.owner=platform",
        ],
        text=True,
    )
    deployment = next(doc for doc in yaml.safe_load_all(rendered) if doc["kind"] == "Deployment")
    annotations = deployment["spec"]["template"]["metadata"]["annotations"]
    assert rendered.count("checksum/opa-policies:") == 1
    assert re.fullmatch(r"[0-9a-f]{64}", annotations["checksum/opa-policies"])
    assert annotations["owner"] == "platform"
