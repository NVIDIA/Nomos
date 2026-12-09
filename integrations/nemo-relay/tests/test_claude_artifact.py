# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Check opt-in digesting of Claude's persisted Bash output."""

import hashlib
import os

import pytest

from nemo_relay_nomos.claude_artifact import ArtifactPolicy, artifact_digest


def result(path, size):
    return {"persistedOutputPath": str(path), "persistedOutputSize": size}


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"root": "/"},
        {"root": "../work"},
        {"root": "/session/../work"},
        {"root": "//session"},
        {"root": "/session", "cwd": "/"},
        {"root": "/session", "max_bytes": 0},
        {"root": "/session", "max_bytes": True},
        {"root": "/session", "max_bytes": 8388609},
    ],
)
def test_invalid_policy(value):
    with pytest.raises(ValueError):
        ArtifactPolicy.from_config(value)


def test_no_file_access_without_valid_reference_or_opt_in(tmp_path, monkeypatch):
    target = tmp_path / "out"
    policy = ArtifactPolicy.from_config({"root": str(tmp_path), "max_bytes": 5})

    def unexpected_open(*_args, **_kwargs):
        pytest.fail("invalid or disabled reference should not open a file")

    monkeypatch.setattr(os, "open", unexpected_open)
    assert artifact_digest(result(target, 1), ArtifactPolicy.from_config(None)) is None
    for value in (None, {}, result(target, True), result(target, -1), result(target, 6), result(tmp_path, 1)):
        assert artifact_digest(value, policy) is None
    assert artifact_digest(result(tmp_path.parent / "elsewhere", 1), policy) is None


@pytest.mark.parametrize("data", [b"", b"result", bytes(range(256)) * 1024])
def test_hashes_whole_regular_file(tmp_path, data):
    path = tmp_path / "result"
    path.write_bytes(data)
    policy = ArtifactPolicy.from_config({"root": str(tmp_path)})
    assert artifact_digest(result(path, len(data)), policy) == {
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def test_refuses_missing_links_special_and_changed_files(tmp_path):
    root = tmp_path / "results"
    root.mkdir(mode=0o700)
    subdir = root / "nested"
    subdir.mkdir()
    file = subdir / "file"
    file.write_bytes(b"test")
    link = root / "file-link"
    link.symlink_to(file)
    dir_link = root / "dir-link"
    dir_link.symlink_to(subdir, target_is_directory=True)
    root_link = tmp_path / "root-link"
    root_link.symlink_to(root, target_is_directory=True)
    fifo = root / "fifo"
    os.mkfifo(fifo)
    policy = ArtifactPolicy.from_config({"root": str(root)})
    for path, size in ((link, 4), (dir_link / "file", 4), (subdir, 0), (fifo, 0), (root / "missing", 0)):
        assert artifact_digest(result(path, size), policy) is None
    assert artifact_digest(result(file, 3), policy) is None
    linked_policy = ArtifactPolicy.from_config({"root": str(root_link)})
    assert artifact_digest(result(root_link / "nested/file", 4), linked_policy) is None
    os.link(file, root / "second-name")
    assert artifact_digest(result(file, 4), policy) is None


def test_root_and_nested_directory_permissions(tmp_path):
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    nested = root / "sub"
    nested.mkdir(mode=0o755)
    path = nested / "data"
    path.write_bytes(b"data")
    policy = ArtifactPolicy.from_config({"root": str(root)})
    root.chmod(0o755)
    assert artifact_digest(result(path, 4), policy) is not None
    root.chmod(0o775)
    assert artifact_digest(result(path, 4), policy) is None
    root.chmod(0o700)
    nested.chmod(0o777)
    assert artifact_digest(result(path, 4), policy) is None


@pytest.mark.parametrize("change", ["rewrite", "replace", "short_read"])
def test_never_signs_incomplete_or_changed_file(tmp_path, monkeypatch, change):
    path = tmp_path / "data"
    path.write_bytes(b"a" * 100000)
    policy = ArtifactPolicy.from_config({"root": str(tmp_path)})
    system_read = os.read

    def read_and_change(fd, n):
        data = system_read(fd, n)
        if change == "short_read":
            return b""
        if change == "rewrite":
            path.write_bytes(b"altered")
        elif change == "replace":
            new = tmp_path / "new"
            new.write_bytes(b"b" * 100000)
            new.replace(path)
        return data

    monkeypatch.setattr(os, "read", read_and_change)
    assert artifact_digest(result(path, 100000), policy) is None
