# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared shell destination fields for Writ signing and verification."""

from __future__ import annotations

import re
from typing import Annotated, Final, Literal

from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
)
from pydantic.json_schema import SkipJsonSchema

SHELL_DESTINATION_WRIT_VERSION: Final = 3
_DESTINATION_ID = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,253}[a-z0-9])?")


def is_shell_destination_id(value: str) -> bool:
    """Check an exact deployment ID without normalizing or resolving aliases."""
    return _DESTINATION_ID.fullmatch(value) is not None


class ShellWritBinding(BaseModel):
    """Version and destination fields shared by shell Writ signers and verifiers."""

    writ_version: Literal[3] | Annotated[None, SkipJsonSchema()] = Field(
        default_factory=lambda: None
    )
    target_host: str | None = None

    @field_validator("writ_version", mode="before")
    @classmethod
    def validate_writ_version(cls, value: object) -> object:
        if type(value) is not int or value != SHELL_DESTINATION_WRIT_VERSION:
            raise ValueError("shell writ_version must be integer 3")
        return value

    @model_serializer(mode="wrap")
    def serialize_binding(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        # Keep the unversioned wire format compatible with earlier factories.
        if self.writ_version is None:
            data.pop("writ_version", None)
        if self.target_host is None:
            data.pop("target_host", None)
        return data

    def destination_fields_for_signing(self) -> dict[str, int | str | None]:
        if self.writ_version is None and self.target_host is None:
            # Preserve legacy signatures over the unversioned format.
            return {}
        return {"writ_version": self.writ_version, "target_host": self.target_host}
