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
        yaml_endpoint = validated.openshell.endpoint
        env_endpoint = os.environ.get("OPENSHELL_ENDPOINT")
        if config.destination_id:
            # The deployment declares the destination ID and its backend together.
            if not yaml_endpoint:
                raise ValueError("executor.destination_id requires openshell.endpoint in YAML")
            if env_endpoint and env_endpoint.rstrip("/") != yaml_endpoint.rstrip("/"):
                raise ValueError(
                    "OPENSHELL_ENDPOINT must match openshell.endpoint in YAML "
                    "when executor.destination_id is set"
                )
            config.openshell_endpoint = yaml_endpoint
        else:
            config.openshell_endpoint = env_endpoint or yaml_endpoint
        config.openshell_request_timeout = int(
            os.environ.get("OPENSHELL_REQUEST_TIMEOUT", str(validated.openshell.request_timeout))
        )
        return config
