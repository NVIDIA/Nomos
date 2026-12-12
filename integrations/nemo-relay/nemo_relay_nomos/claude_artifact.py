# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Optional digest of a Claude Bash result file beneath a private session output directory."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import PurePosixPath

_MAX_BYTES = 8 * 1024 * 1024
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _absolute_path(value: object) -> PurePosixPath:
    if type(value) is not str or len(value) > 4096 or "\x00" in value:
        raise ValueError("Invalid Claude artifact path")
    path = PurePosixPath(value)
    if path.root != "/" or path.as_posix() != value or len(path.parts) < 2 or ".." in path.parts:
        raise ValueError("Invalid Claude artifact path")
    return path


@dataclass(frozen=True)
class ArtifactPolicy:
    """Supervisor-owned root for this session and a ceiling on bytes read per observation."""

    root: PurePosixPath
    max_bytes: int

    @classmethod
    def from_config(cls, value: object) -> ArtifactPolicy | None:
        if value is None:
            return None
        if not isinstance(value, dict) or set(value) not in ({"root"}, {"root", "max_bytes"}):
            raise ValueError("Invalid Claude artifact policy")
        limit = value.get("max_bytes", _MAX_BYTES)
        if type(limit) is not int or not 0 < limit <= _MAX_BYTES:
            raise ValueError("Invalid Claude artifact byte limit")
        return cls(_absolute_path(value["root"]), limit)


def _hash_file(parent: int, name: str, size: int) -> dict[str, str | int] | None:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or before.st_size != size
        ):
            return None
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            block = os.read(fd, min(65536, remaining))
            if not block:
                return None
            digest.update(block)
            remaining -= len(block)
        after = os.fstat(fd)
        if (
            after.st_size != size
            or after.st_mtime_ns != before.st_mtime_ns
            or after.st_ctime_ns != before.st_ctime_ns
            or not os.path.samestat(after, os.stat(name, dir_fd=parent, follow_symlinks=False))
        ):
            return None
        return {"sha256": digest.hexdigest(), "bytes": size}
    finally:
        os.close(fd)


def artifact_digest(result: object, policy: ArtifactPolicy | None) -> dict[str, str | int] | None:
    """Hash every byte or omit the digest. Only the resulting metadata is sent to the broker."""
    if policy is None or not isinstance(result, dict):
        return None
    size = result.get("persistedOutputSize")
    if type(size) is not int or not 0 <= size <= policy.max_bytes:
        return None
    try:
        path = _absolute_path(result.get("persistedOutputPath"))
        if policy.root not in path.parents:
            return None
        # Keep each directory pinned as we open its child. A renamed directory or symlink
        # cannot redirect a subsequent lookup through an unchecked ancestor.
        private = False
        parent = os.open("/", _DIRECTORY)
        try:
            for level, name in enumerate(path.parts[1:-1], start=2):
                child = os.open(name, _DIRECTORY, dir_fd=parent)
                os.close(parent)
                parent = child
                directory = os.fstat(parent)
                owned = directory.st_uid == os.getuid() and not (directory.st_mode & 0o022)
                # Claude creates tool-results as 0755 even under a private session directory.
                # An owner-only ancestor protects it if every intervening directory is trusted.
                private = owned and (private or not (directory.st_mode & 0o077))
                if level >= len(policy.root.parts) and not private:
                    return None
            return _hash_file(parent, path.name, size)
        finally:
            os.close(parent)
    except (OSError, ValueError):
        return None
