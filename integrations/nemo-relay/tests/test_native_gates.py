# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Regression cases for the source, dependency and coverage checks."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "native_gates.py"
SPEC = importlib.util.spec_from_file_location("native_gates", SCRIPT)
gates = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gates)


def fixture_manifest():
    return {
        "dependencies": {
            "native_contracts": [],
            "repository": [],
            "native_core": ["native_contracts", "repository"],
            "native_codex": ["native_contracts"],
        },
        "vendor_allowlist": {"sqlite3": ["repository"], "nemo_relay_plugin": []},
        "environment_readers": {"native_codex": ["codex_main"]},
    }


def report(covered=95, branches=0, filename="nemo_relay_nomos/native_core.py"):
    return {
        "meta": {"branch_coverage": True},
        "files": {
            filename: {
                "summary": {
                    "num_statements": 100,
                    "covered_lines": covered,
                    "num_branches": 0,
                    "covered_branches": branches,
                }
            }
        },
    }


def config():
    return {
        "tool": {
            "coverage": {
                "run": {"branch": True, "source": ["nemo_relay_nomos"]},
                "report": {"fail_under": 90},
            }
        }
    }


def baseline(covered=95):
    return {"covered": covered, "total": 100, "files": ["nemo_relay_nomos/native_core.py"], **config()}


class NativeGatesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gates-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "integrations" / "nemo-relay"
        self.root.mkdir(parents=True)
        (self.root / "nemo_relay_nomos").mkdir()
        (self.root / "tests").mkdir()
        self.manifest = fixture_manifest()
        self.write("native_contracts", "VALUE = 1\n")
        self.write("repository", "import sqlite3\n")
        self.write("native_core", "from .native_contracts import VALUE\n")
        self.write("native_codex", "from .native_contracts import VALUE\n")

    def write(self, module, text):
        path = self.root / "nemo_relay_nomos" / (module + ".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def refuse(self, phrase, function, *args):
        with self.assertRaisesRegex(gates.Refusal, phrase):
            function(*args)

    def arch(self):
        return gates.architecture_check(self.root, self.manifest)

    def state(self):
        return gates.state_check(self.root, self.manifest)

    def test_allowed_imports_and_state(self):
        self.assertEqual(self.arch()["native_codex"], ["native_contracts"])
        self.assertTrue(self.state())

    def test_refuses_cli_import_core(self):
        self.write("native_codex", "from .native_core import NativeCore\n")
        self.refuse("undeclared dependency", self.arch)

    def test_refuses_type_checking_import(self):
        self.write(
            "native_codex",
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n from .repository import EvidenceStore\n",
        )
        self.refuse("undeclared dependency", self.arch)

    def test_refuses_client_broker_import_even_if_edge_declared(self):
        self.manifest["dependencies"]["native_codex"] = ["native_core"]
        self.write("native_codex", "from .native_core import NativeCore\n")
        self.refuse("client imports broker", self.arch)

    def test_refuses_sqlite_outside_adapter(self):
        self.write("native_codex", "import sqlite3 as db\n")
        self.refuse("vendor owner", self.arch)

    def test_refuses_vendor_type_in_contract(self):
        self.write("native_contracts", "from nemo_relay_plugin import WorkerPlugin\n")
        self.refuse("vendor owner", self.arch)

    def test_catching_sqlite_exception_cannot_become_sql_api(self):
        self.manifest["vendor_allowlist"]["sqlite3"].append("native_codex")
        self.manifest["allowed_symbols"] = {"native_codex": {"sqlite3": ["Error"]}}
        self.write("native_codex", "import sqlite3 as db\ndef hook():\n try: pass\n except db.Error: pass\n")
        self.arch()
        self.write("native_codex", 'import sqlite3 as db\ndef hook():\n return db.connect(":memory:")\n')
        self.refuse("restricted vendor", self.arch)
        self.write("native_codex", "from sqlite3 import connect as open_db\n")
        self.refuse("restricted vendor", self.arch)
        self.write("native_codex", "import sqlite3 as db\ndef hook():\n return db\n")
        self.refuse("restricted vendor", self.arch)

    def test_native_package_initializer_must_be_lazy(self):
        self.manifest["dependencies"]["plugin"] = []
        self.manifest["dependencies"]["__init__"] = ["plugin"]
        self.write("plugin", "VALUE = 1\n")
        self.write("__init__", "from .plugin import NomosPlugin\n")
        self.refuse("eager package initializer", self.arch)
        self.write(
            "__init__", "def __getattr__(name):\n from .plugin import NomosPlugin\n return NomosPlugin\n"
        )
        self.arch()
        self.write(
            "__init__",
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n from .plugin import NomosPlugin\n",
        )
        self.arch()

    def test_worker_environment_stays_in_composition_root(self):
        self.write("worker", 'import os\nCURRENT = os.environ["CURRENT"]\n')
        self.refuse("environment", self.state)
        self.manifest["environment_readers"]["worker"] = ["main"]
        self.write("worker", 'import os\ndef main():\n return os.environ.get("CURRENT")\n')
        self.assertTrue(self.state())

    def test_refuses_unknown_vendor(self):
        self.write("native_core", "import unknown_vendor\n")
        self.refuse("undeclared vendor", self.arch)

    def test_refuses_unknown_module(self):
        self.write("native_dummy", "VALUE = 1\n")
        self.refuse("unmanifested module", self.arch)

    def test_resolves_relative_package_alias_and_absolute_module_alias(self):
        self.write(
            "native_codex",
            "from . import native_contracts as c\nimport nemo_relay_nomos.native_contracts as d\n",
        )
        self.assertEqual(self.arch()["native_codex"], ["native_contracts"])

    def test_refuses_dynamic_import_alias(self):
        self.write("native_codex", "from importlib import import_module as load\nvalue = load('os')\n")
        self.refuse("dynamic escape", self.arch)

    def test_refuses_eval_and_wildcard(self):
        self.write("native_codex", "eval(1)\n")
        self.refuse("dynamic escape", self.arch)
        self.write("native_codex", "from .native_contracts import *\n")
        self.refuse("wildcard", self.arch)

    def test_refuses_unpaired_module_and_accepts_pair(self):
        paths = ["nemo_relay_nomos/native_dummy.py"]
        self.write("native_dummy", "VALUE = 1\n")
        self.refuse("paired test", gates.modules_check, self.root, paths)
        paths.append("tests/test_native_dummy.py")
        (self.root / paths[-1]).write_text("def test_dummy(): pass\n")
        self.assertTrue(gates.modules_check(self.root, paths))

    def test_checks_rename_deletion_and_untracked_with_whitespace(self):
        checkout = Path(self.temp.name)

        def git(*args):
            return subprocess.check_output(["git", "-C", str(checkout), *args], stderr=subprocess.PIPE)

        git("init", "-q")
        unrelated = checkout / "unrelated.py"
        unrelated.write_text("x=0")
        git("-c", "user.name=Gate fixture", "-c", "user.email=gate@example.invalid", "add", ".")
        git(
            "-c",
            "user.name=Gate fixture",
            "-c",
            "user.email=gate@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )
        base = git("rev-parse", "HEAD").decode().strip()
        unrelated.write_text("x=1")
        (checkout / "outside-untracked.py").write_text("x=1")
        original = self.root / "nemo_relay_nomos/native_codex.py"
        original.rename(self.root / "nemo_relay_nomos/renamed file.py")
        (self.root / "untracked\nfile.py").write_text("x=1")
        paths = gates.changed_paths(self.root, base)
        self.assertEqual(
            paths,
            ["nemo_relay_nomos/native_codex.py", "nemo_relay_nomos/renamed file.py", "untracked\nfile.py"],
        )

    def test_refuses_global_current_call(self):
        self.write("native_core", "current_call = {}\n")
        self.refuse("module-global", self.state)

    def test_refuses_global_store_constructor(self):
        self.write("native_core", "store = EvidenceStore()\n")
        self.refuse("module-global", self.state)

    def test_refuses_environment_alias_outside_main(self):
        self.write("native_codex", "from os import getenv as read\ndef hook():\n return read('KEY')\n")
        self.refuse("environment", self.state)

    def test_refuses_environment_import_alias(self):
        self.write("native_codex", 'from os import environ as e\nCURRENT = e["CURRENT"]\n')
        self.refuse("environment alias", self.state)

    def test_refuses_environment_global_and_accepts_composition(self):
        self.write("native_codex", "import os\nCURRENT = os.environ['CURRENT']\n")
        self.refuse("environment", self.state)
        self.write("native_codex", "import os\ndef codex_main():\n return os.environ.get('VALUE')\n")
        self.assertTrue(self.state())

    def test_refuses_client_store_signer_and_sqlite_alias(self):
        for text in [
            "from .repository import EvidenceStore as Store\ndef hook():\n return Store()\n",
            "from .signing import PluginSigner as Signer\ndef hook():\n return Signer()\n",
            'import sqlite3 as db\ndef hook():\n return db.connect(":memory:")\n',
        ]:
            self.write("native_codex", text)
            self.refuse("constructs store|signing seed", self.state)

    def test_refuses_global_reassignment_and_mutable_function_default(self):
        self.write("native_core", "def capture():\n global current\n current = 1\n")
        self.refuse("global runtime", self.state)
        self.write("native_core", "def capture(value=[]):\n pass\n")
        self.refuse("function default", self.state)

    def test_coverage_accepts_measured_equal_and_refuses_regression(self):
        self.assertTrue(gates.coverage_check(baseline(), report(), config()))
        self.refuse("regression", gates.coverage_check, baseline(), report(94), config())
        self.refuse("regression", gates.coverage_check, baseline(89), report(89), config())

    def test_refuses_new_module_coverage_dilution(self):
        current = report()
        current["files"].update(report(80, filename="nemo_relay_nomos/native_codex.py")["files"])
        self.refuse("regression", gates.coverage_check, baseline(), current, config())
        self.refuse(
            "below 90",
            gates.coverage_check,
            baseline(),
            current,
            config(),
            "nemo_relay_nomos/native_codex.py",
        )

    def test_refuses_missing_branch_file_and_weakened_config(self):
        current = report()
        current["meta"]["branch_coverage"] = False
        self.refuse("branch coverage", gates.coverage_check, baseline(), current, config())
        self.refuse(
            "missing coverage file", gates.coverage_check, baseline(), report(filename="other.py"), config()
        )
        policy = config()
        policy["tool"]["coverage"]["report"]["fail_under"] = 89
        self.refuse("floor", gates.coverage_check, baseline(), report(), policy)
        policy = config()
        policy["tool"]["coverage"]["run"]["omit"] = ["native*"]
        self.refuse("weakens", gates.coverage_check, baseline(), report(), policy)
        policy = config()
        policy["tool"]["coverage"]["report"]["exclude_also"] = [".*"]
        self.refuse("policy differs", gates.coverage_check, baseline(), report(), policy)

    def test_refuses_duplicate_json_keys_and_traversal(self):
        path = self.root / "bad.json"
        path.write_text('{"a": 1, "a": 2}')
        self.refuse("duplicate JSON", gates.read_json, path)
        self.refuse("unsafe relative", gates.safe_relative, "../other.py")

    def test_cli_rejects_invalid_import_graph(self):
        manifest = self.root / "policy.toml"
        manifest.write_text('[dependencies]\nnative_core = ["missing"]\n')
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "architecture",
                "--root",
                str(self.root),
                "--manifest",
                "policy.toml",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown dependency", result.stderr)

    def test_refuses_dependency_cycle(self):
        self.manifest["dependencies"]["native_contracts"] = ["native_core"]
        self.refuse("cycle", self.arch)

    def test_refuses_private_symbol_import(self):
        self.write("native_codex", "from .native_contracts import _internal\n")
        self.refuse("private symbol", self.arch)


if __name__ == "__main__":
    unittest.main(verbosity=2)
