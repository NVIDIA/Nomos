# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Focused native-governance structure checks; no product imports or third-party dependencies.

Run from the integration directory.
Static checks are structural evidence, not proof of runtime authorization or custody.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import math
import pathlib
import subprocess
import sys
import tomllib
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter

PACKAGE = "nemo_relay_nomos"


class Refusal(ValueError):
    """Policy or input could not be verified."""


def read_json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise Refusal(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    return json.loads(pathlib.Path(path).read_text(), object_pairs_hook=unique)


def check_dependencies(graph):
    for name, dependencies in graph.items():
        for dep in dependencies:
            if dep not in graph:
                raise Refusal(f"unknown dependency: {name} -> {dep}")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise Refusal(f"dependency cycle: {exc.args[1]}") from exc


def safe_relative(name):
    path = pathlib.PurePosixPath(name)
    if not name or path.is_absolute() or ".." in path.parts:
        raise Refusal(f"unsafe relative path: {name}")
    return path


def source_files(root):
    package = root / PACKAGE
    if not package.is_dir():
        raise Refusal(f"missing package: {package}")
    result = {}
    for path in sorted(package.rglob("*.py")):
        if path.is_symlink() or any(p.is_symlink() for p in path.parents if p != root):
            raise Refusal(f"symlink source: {path}")
        module = ".".join(path.relative_to(package).with_suffix("").parts)
        if module.endswith(".__init__"):
            module = module[:-9]
        if module in result:
            raise Refusal(f"ambiguous module: {module}")
        result[module] = (path, ast.parse(path.read_text(), filename=str(path)))
    return result


def qualified(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return qualified(node.value) + "." + node.attr
    return ""


def imports(module, path, tree):
    """Resolve all branches including TYPE_CHECKING, aliases and relative imports."""
    package = PACKAGE + ("." + module if module != "__init__" else "")
    parent = package if path.name == "__init__.py" else package.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node, alias.name, alias.asname or alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            target = node.module or ""
            if node.level:
                try:
                    target = importlib.util.resolve_name("." * node.level + target, parent)
                except (ImportError, ValueError) as exc:
                    raise Refusal(f"invalid relative import in {path}:{node.lineno}") from exc
            for alias in node.names:
                if alias.name == "*":
                    raise Refusal(f"wildcard import in {path}:{node.lineno}")
                full = target + "." + alias.name
                yield node, full, alias.asname or alias.name


def architecture_check(root, manifest):
    graph = manifest["dependencies"]
    check_dependencies(graph)
    source = source_files(root)
    actual = {name: set() for name in source}
    # A native import must not eagerly initialize the Relay SDK through package __init__.
    if any(name.startswith("native_") for name in source) and "__init__" in source:
        init_path, init_tree = source["__init__"]
        init_aliases = {alias: target for _node, target, alias in imports("__init__", init_path, init_tree)}

        def eager(nodes):
            for node in nodes:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if (
                    isinstance(node, ast.If)
                    and isinstance(node.test, ast.Name)
                    and init_aliases.get(node.test.id) == "typing.TYPE_CHECKING"
                ):
                    yield from eager(node.orelse)
                    continue
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    yield node
                yield from eager(list(ast.iter_child_nodes(node)))

        for node in eager(init_tree.body):
            subtree = ast.Module(body=[node], type_ignores=[])
            for _node, target, _alias in imports("__init__", init_path, subtree):
                if target.startswith(PACKAGE + ".plugin") or target.split(".")[0] in {
                    "nemo_relay",
                    "nemo_relay_plugin",
                }:
                    raise Refusal(
                        "eager package initializer crosses native/vendor boundary; use lazy compatible NomosPlugin export"
                    )
    vendor = manifest["vendor_allowlist"]
    for module, (path, tree) in source.items():
        if module not in graph:
            raise Refusal(f"unmanifested module: {module}")
        aliases = {alias: target for _node, target, alias in imports(module, path, tree)}
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for vendor_name, symbols in manifest.get("allowed_symbols", {}).get(module, {}).items():
            for _node, target, _alias in imports(module, path, tree):
                if (
                    target.startswith(vendor_name + ".")
                    and target.removeprefix(vendor_name + ".") not in symbols
                ):
                    raise Refusal(f"restricted vendor symbol violation: {module} imports {target}")
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Name, ast.Attribute)):
                    continue
                name = qualified(node)
                head, _, tail = name.partition(".")
                target = aliases.get(head, head) + ("." + tail if tail else "")
                if target == vendor_name:
                    parent = parents.get(node)
                    if not isinstance(parent, ast.Attribute) or parent.attr not in symbols:
                        raise Refusal(f"restricted vendor module escape: {module}:{node.lineno}")
                elif (
                    target.startswith(vendor_name + ".")
                    and target.removeprefix(vendor_name + ".") not in symbols
                ):
                    raise Refusal(f"restricted vendor symbol violation: {module}:{node.lineno}: {target}")
        for _node, target, _alias in imports(module, path, tree):
            top = target.split(".")[0]
            if top == PACKAGE:
                suffix = target.removeprefix(PACKAGE + ".")
                candidates = [n for n in graph if suffix == n or suffix.startswith(n + ".")]
                if not candidates:
                    raise Refusal(f"unknown internal import: {module} -> {target}")
                dependency = max(candidates, key=len)
                if dependency != module:
                    actual[module].add(dependency)
                    if dependency not in graph[module]:
                        raise Refusal(f"undeclared dependency: {module} -> {dependency}")
                    if module in {
                        "native_codex",
                        "native_claude",
                        "native_relay",
                        "native_codec",
                        "native_rpc",
                    } and dependency in {"native_core", "native_broker"}:
                        raise Refusal(f"client imports broker implementation: {module} -> {dependency}")
                    imported_name = target[len(PACKAGE + "." + dependency) :].lstrip(".")
                    if imported_name.startswith("_") and (module, dependency) != (
                        "native_broker",
                        "native_rpc",
                    ):
                        raise Refusal(f"private symbol import: {target}")
            elif top in vendor:
                if module not in vendor[top]:
                    raise Refusal(f"vendor owner violation: {module} imports {top}")
            elif top not in sys.stdlib_module_names and top != "__future__":
                raise Refusal(f"undeclared vendor: {module} imports {top}")
        if module.startswith("native_"):
            aliases = {alias: target for _node, target, alias in imports(module, path, tree)}
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    name = qualified(node.func)
                    head, _, tail = name.partition(".")
                    expanded = aliases.get(head, head) + ("." + tail if tail else "")
                    if head in {
                        "eval",
                        "exec",
                        "__import__",
                        "getattr",
                        "globals",
                        "locals",
                        "compile",
                    } or expanded.startswith(
                        ("importlib.", "runpy.", "builtins.eval", "builtins.exec", "builtins.__import__")
                    ):
                        raise Refusal(f"dynamic escape: {module}:{node.lineno}: {expanded}")
    return {name: sorted(edges) for name, edges in actual.items()}


def state_check(root, manifest):
    exceptions = manifest.get("environment_readers", {})
    clients = {"native_codex", "native_claude", "native_relay", "native_rpc", "native_codec"}
    for module, (path, tree) in source_files(root).items():
        if not module.startswith("native_") and module != "worker":
            continue
        aliases = {alias: target for _n, target, alias in imports(module, path, tree)}

        class Inspect(ast.NodeVisitor):
            def __init__(self, module, aliases, exceptions, clients):
                self.module = module
                self.aliases = aliases
                self.exceptions = exceptions
                self.clients = clients
                self.functions = []
                self.in_class = 0

            def expanded(self, node):
                name = qualified(node)
                head, _, tail = name.partition(".")
                return self.aliases.get(head, head) + ("." + tail if tail else "")

            def fail(self, node, text):
                raise Refusal(f"state violation: {self.module}:{node.lineno}: {text}")

            def visit_Global(self, node):
                self.fail(node, "global runtime mutation")

            def visit_FunctionDef(self, node):
                for default in node.args.defaults + [d for d in node.args.kw_defaults if d is not None]:
                    if any(isinstance(n, (ast.List, ast.Dict, ast.Set, ast.Call)) for n in ast.walk(default)):
                        self.fail(default, "mutable/eager function default")
                # Decorators and defaults execute in the enclosing scope.
                for item in (
                    node.decorator_list
                    + node.args.defaults
                    + [d for d in node.args.kw_defaults if d is not None]
                ):
                    self.visit(item)
                self.functions.append(node.name)
                for item in node.body:
                    self.visit(item)
                self.functions.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(self, node):
                self.in_class += 1
                self.generic_visit(node)
                self.in_class -= 1

            def visit_Assign(self, node):
                if (not self.functions and (not self.in_class)) and (
                    any(
                        isinstance(
                            n,
                            (
                                ast.List,
                                ast.Dict,
                                ast.Set,
                                ast.ListComp,
                                ast.DictComp,
                                ast.SetComp,
                                ast.GeneratorExp,
                                ast.Call,
                                ast.Await,
                            ),
                        )
                        for n in ast.walk(node.value)
                    )
                ):
                    self.fail(node, "module-global mutable/eager runtime state")
                self.generic_visit(node)

            def visit_AnnAssign(self, node):
                if (node.value is not None and (not self.functions) and (not self.in_class)) and (
                    any(isinstance(n, (ast.List, ast.Dict, ast.Set, ast.Call)) for n in ast.walk(node.value))
                ):
                    self.fail(node, "module-global mutable/eager runtime state")
                self.generic_visit(node)

            def visit_Name(self, node):
                if (self.expanded(node) in {"os.environ", "os.environb", "os.getenv"}) and (
                    not self.functions or self.functions[0] not in self.exceptions.get(self.module, [])
                ):
                    self.fail(node, "environment alias outside declared composition function")

            def visit_Attribute(self, node):
                name = self.expanded(node)
                if (name in {"os.environ", "os.getenv", "os.environb"}) and (
                    not self.functions or self.functions[0] not in self.exceptions.get(self.module, [])
                ):
                    self.fail(node, "environment read outside declared composition function")
                self.generic_visit(node)

            def visit_Call(self, node):
                name = self.expanded(node.func)
                if (name in {"os.getenv", "os.environ.get"} or name.endswith(".resolve_tree")) and (
                    not self.functions or self.functions[0] not in self.exceptions.get(self.module, [])
                ):
                    self.fail(node, "environment resolution outside composition function")
                if self.module in self.clients and (
                    name.endswith(".EvidenceStore")
                    or name.endswith(".PluginSigner")
                    or name.startswith("sqlite3.")
                    or name.endswith(".from_seed_file")
                    or name.endswith(".from_seed")
                ):
                    self.fail(node, "hook/Relay client constructs store or loads signing seed")
                if name.startswith(("logging.", "logger.", "print")):
                    for item in list(node.args) + [kw.value for kw in node.keywords]:
                        if any(qualified(n).endswith("environ") for n in ast.walk(item)):
                            self.fail(node, "credential environment logging")
                self.generic_visit(node)

        Inspect(module, aliases, exceptions, clients).visit(tree)
    return True


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.PIPE)


def changed_paths(root, base):
    # --no-renames checks both old and new names; NUL framing preserves spaces/newlines.
    tracked = git(root, "diff", "--relative", "--no-renames", "--name-only", "-z", base, "--", ".")
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    return sorted({p.decode("utf-8", "surrogateescape") for p in (tracked + untracked).split(b"\0") if p})


def modules_check(root, paths):
    changed = set(paths)
    for name in paths:
        if name.startswith(PACKAGE + "/") and name.endswith(".py"):
            path = root / name
            if not path.exists():
                continue
            own_test = "tests/test_" + path.stem + ".py"
            if own_test not in changed or not (root / own_test).is_file():
                raise Refusal(f"module change lacks paired test in diff: {name} requires {own_test}")
    return True


def coverage_ratio(report, names=None):
    files = report["files"]
    selected = list(files) if names is None else names
    if not selected:
        raise Refusal("empty coverage selection")
    covered = total = 0
    for name in selected:
        if name not in files:
            raise Refusal(f"missing coverage file: {name}")
        summary = files[name]["summary"]
        for key in ("num_statements", "covered_lines", "num_branches", "covered_branches"):
            if type(summary.get(key)) is not int or summary[key] < 0:
                raise Refusal(f"invalid branch coverage count: {name}/{key}")
        covered += summary["covered_lines"] + summary["covered_branches"]
        total += summary["num_statements"] + summary["num_branches"]
        if (
            summary["covered_lines"] > summary["num_statements"]
            or summary["covered_branches"] > summary["num_branches"]
        ):
            raise Refusal(f"invalid covered count: {name}")
    if not total or report.get("meta", {}).get("branch_coverage") is not True:
        raise Refusal("missing measured branch coverage")
    return Fraction(covered, total)


def coverage_check(baseline, current, config, module=None):
    minimum = Fraction(9, 10)
    run = config["tool"]["coverage"]["run"]
    options = config["tool"]["coverage"]["report"]
    floor = options.get("fail_under", 0)
    if not isinstance(floor, (int, float)) or not math.isfinite(floor) or floor < 90:
        raise Refusal("coverage configured floor below 90")
    if (
        run.get("branch") is not True
        or run.get("source") != [PACKAGE]
        or run.get("omit")
        or options.get("omit")
    ):
        raise Refusal("branch/source/omit weakens coverage")
    if config["tool"]["coverage"] != baseline["tool"]["coverage"]:
        raise Refusal("coverage policy differs from the measured baseline")
    if module:
        safe_relative(module)
        if coverage_ratio(current, [module]) < minimum:
            raise Refusal(f"module branch coverage below 90%: {module}")
    else:
        before = Fraction(baseline["covered"], baseline["total"])
        after = coverage_ratio(current, baseline["files"])
        if after < max(before, minimum) or coverage_ratio(current) < max(before, minimum):
            raise Refusal("coverage ratchet regression")
        for name in current["files"]:
            if (
                pathlib.PurePosixPath(name).name.startswith("native_")
                and coverage_ratio(current, [name]) < minimum
            ):
                raise Refusal(f"module branch coverage below 90%: {name}")
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["architecture", "state", "modules", "coverage"])
    parser.add_argument("--root", type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument("--manifest", type=pathlib.Path, default=pathlib.Path(".ci/native-imports.toml"))
    parser.add_argument("--base")
    parser.add_argument("--baseline", type=pathlib.Path, default=pathlib.Path(".ci/coverage.toml"))
    parser.add_argument("--current", type=pathlib.Path)
    parser.add_argument("--module")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command in {"architecture", "state"}:
            manifest = tomllib.loads((root / args.manifest).read_text())
            if args.command == "architecture":
                architecture_check(root, manifest)
            else:
                state_check(root, manifest)
        elif args.command == "modules":
            if not args.base:
                raise Refusal("modules requires --base")
            modules_check(root, changed_paths(root, args.base))
        else:
            if not args.current:
                raise Refusal("coverage requires --current")
            config = tomllib.loads((root / "pyproject.toml").read_text())
            baseline = tomllib.loads((root / args.baseline).read_text())
            coverage_check(baseline, read_json(root / args.current), config, args.module)
    except (
        Refusal,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        SyntaxError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"REFUSE {args.command}: {exc}", file=sys.stderr)
        return 1
    print(f"PASS {args.command}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
