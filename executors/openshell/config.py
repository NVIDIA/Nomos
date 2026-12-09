# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Configuration for the OpenShell trusted executor."""

import os
from dataclasses import dataclass
from typing import Self

from executors.docker.config import ExecutorConfig
from executors.docker.config_schema import ExecutorYamlConfig


@dataclass
class OpenShellExecutorConfig(ExecutorConfig):
    """Docker executor config plus OpenShell backend settings."""

    openshell_endpoint: str = ""
    openshell_request_timeout: int = 30

    @classmethod
    def from_env(cls) -> Self:
        config = super().from_env()
        config.openshell_endpoint = os.environ.get("OPENSHELL_ENDPOINT", "")
        config.openshell_request_timeout = int(os.environ.get("OPENSHELL_REQUEST_TIMEOUT", "30"))
        return config

    @classmethod
    def _from_validated_yaml(cls, validated: ExecutorYamlConfig, config_path: str) -> Self:
        config = super()._from_validated_yaml(validated, config_path)
        config.openshell_endpoint = (
            os.environ.get("OPENSHELL_ENDPOINT") or validated.openshell.endpoint
        )
        config.openshell_request_timeout = int(
            os.environ.get("OPENSHELL_REQUEST_TIMEOUT", str(validated.openshell.request_timeout))
        )
        return config
