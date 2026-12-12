# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Package imports keep standalone native components independent of Relay."""

import subprocess
import sys

import pytest


def test_package_import_does_not_initialize_plugin_or_relay():
    code = """
import importlib.abc
import sys

class RejectRelay(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "nemo_relay_nomos.plugin" or fullname.split(".")[0] in {"nemo_relay", "nemo_relay_plugin"}:
            raise AssertionError("plain package import initialized " + fullname)

sys.meta_path.insert(0, RejectRelay())
import nemo_relay_nomos
assert nemo_relay_nomos.__all__ == ["NomosPlugin"]
assert "nemo_relay_nomos.plugin" not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_public_plugin_export_remains_compatible():
    from nemo_relay_nomos import NomosPlugin
    from nemo_relay_nomos.plugin import NomosPlugin as implementation

    assert NomosPlugin is implementation


def test_unknown_package_export_raises_attribute_error():
    import nemo_relay_nomos

    with pytest.raises(AttributeError, match="unsupported_export"):
        _ = nemo_relay_nomos.unsupported_export
