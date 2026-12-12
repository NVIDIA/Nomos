# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import importlib
import stat
from pathlib import Path

import native_test_paths
import pytest


def test_import_is_read_only_and_concurrent_directories_are_removed(native_test_dir, monkeypatch):
    missing = native_test_dir / "missing"
    monkeypatch.setenv("NOMOS_NATIVE_TEST_ROOT", str(missing))
    importlib.reload(native_test_paths)
    assert not missing.exists()
    base = native_test_dir.parent
    monkeypatch.setenv("NOMOS_NATIVE_TEST_ROOT", str(base))
    with (
        native_test_paths.native_test_directory() as first,
        native_test_paths.native_test_directory() as second,
    ):
        assert first != second and first.parent == second.parent == base
        assert stat.S_IMODE(first.stat().st_mode) == stat.S_IMODE(second.stat().st_mode) == 0o700
    assert not first.exists() and not second.exists()


def test_default_uses_trusted_home_when_xdg_directory_is_unusable(native_test_dir, monkeypatch):
    monkeypatch.delenv("NOMOS_NATIVE_TEST_ROOT", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "relative")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: native_test_dir.parent))
    with native_test_paths.native_test_directory() as path:
        assert path.parent == native_test_dir.parent
    assert not path.exists()


def test_explicit_unsafe_root_is_rejected_without_fallback(native_test_dir, monkeypatch):
    unsafe = native_test_dir / "unsafe"
    unsafe.mkdir()
    unsafe.chmod(0o770)
    monkeypatch.setenv("NOMOS_NATIVE_TEST_ROOT", str(unsafe / "child"))
    with (
        pytest.raises(RuntimeError, match="NOMOS_NATIVE_TEST_ROOT"),
        native_test_paths.native_test_directory(),
    ):
        pytest.fail("A group-writable ancestor was accepted")
    assert not (unsafe / "child").exists()
