# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mechanical Lakos levelization gate for nomos/service and nomos/mcp_server."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NOMOS_DIR = REPO_ROOT / "nomos"
SERVICE_DIR = NOMOS_DIR / "service"
MCP_SERVER_DIR = NOMOS_DIR / "mcp_server"
_LEGACY_NAT_PACKAGE = ".".join(("nomos", "nat"))
_LEGACY_NAT_DIR = NOMOS_DIR / "nat"

MODULE_LEVELS: dict[str, int] = {
    # Level 4: Leaf types shared by evidence verification and service schemas
    "nomos.service.errors": 4,
    "nomos.service.runtime_identity": 4,
    # Level 5: Transport-neutral service contracts & pure helpers
    "nomos.service.audit": 5,
    "nomos.service.schemas": 5,
    "nomos.service.workflow_runtime": 5,
    "nomos.service.telemetry": 5,
    "nomos.service.evidence": 5,
    # Level 6: Orchestrator & management policy
    "nomos.service.management": 6,
    "nomos.service.council_service": 6,
    # Level 7: Registry & standalone CLI
    "nomos.service.registry": 7,
    "nomos.service.cli": 7,
    # Level 8: MCP security & tracing
    "nomos.mcp_server.security": 8,
    "nomos.mcp_server.agent_auth": 8,
    "nomos.mcp_server.delivery_trace": 8,
    # Level 9: MCP tool dispatch
    "nomos.mcp_server.tools": 9,
    # Level 10: Compatibility routes
    "nomos.mcp_server.debug_routes": 10,
    # Level 11: ASGI app factory
    "nomos.mcp_server.app": 11,
    # Level 12: Uvicorn CLI entrypoint
    "nomos.mcp_server.main": 12,
    # Level 13: Python -m launcher wrapper
    "nomos.mcp_server.__main__": 13,
}

FORBIDDEN_NAT_IMPORTS: frozenset[str] = frozenset(
    {
        "nat",
        "nvidia_nat",
        _LEGACY_NAT_PACKAGE,
    }
)

FORBIDDEN_IN_SERVICE: frozenset[str] = FORBIDDEN_NAT_IMPORTS | frozenset(
    {
        "mcp",
        "starlette",
        "uvicorn",
        "nomos.mcp_server",
    }
)


def _module_name(path: Path) -> str:
    rel = path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_import_from(
    current_module: str, node: ast.ImportFrom, *, is_init: bool = False
) -> list[str]:
    if node.level == 0:
        base = node.module or ""
        targets = [base] if base else []
        for alias in node.names:
            if alias.name == "*":
                continue
            targets.append(f"{base}.{alias.name}" if base else alias.name)
        return targets

    # Relative import: for __init__.py, current_module IS the package itself, so
    # level=1 (`.sibling`) keeps all pkg_parts; for regular modules, level=1 strips
    # the module leaf to reach its enclosing package.
    pkg_parts = current_module.split(".")
    strip = node.level - 1 if is_init else node.level
    if strip > len(pkg_parts) or (not is_init and node.level > len(pkg_parts)):
        return []
    anchor = pkg_parts[: len(pkg_parts) - strip]
    if node.module:
        anchor = [*anchor, *node.module.split(".")]
    base = ".".join(anchor)
    targets = [base] if base else []
    for alias in node.names:
        if alias.name == "*":
            continue
        targets.append(f"{base}.{alias.name}" if base else alias.name)
    return targets


def _extract_imported_modules(
    current_module: str, source: str, *, is_init: bool = False
) -> list[str]:
    tree = ast.parse(source, filename=current_module)
    imported: list[str] = []
    importlib_aliases: set[str] = set()
    import_module_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.append(alias.name)
                if alias.name == "importlib":
                    importlib_aliases.add(alias.asname or "importlib")
        elif isinstance(node, ast.ImportFrom):
            imported.extend(_resolve_import_from(current_module, node, is_init=is_init))
            if node.level == 0 and node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_aliases.add(alias.asname or "import_module")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args:
            arg0 = node.args[0]
            if not (isinstance(arg0, ast.Constant) and isinstance(arg0.value, str)):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "import_module"
                and isinstance(func.value, ast.Name)
                and func.value.id in importlib_aliases
            ) or (isinstance(func, ast.Name) and func.id in import_module_aliases):
                imported.append(arg0.value.lstrip("."))
    return imported


def _is_forbidden(target: str, forbidden: frozenset[str]) -> bool:
    for prefix in forbidden:
        if target == prefix or target.startswith(f"{prefix}."):
            return True
    return False


def _package_files(package_dir: Path) -> list[Path]:
    if not package_dir.exists():
        return []
    return sorted(p for p in package_dir.rglob("*.py") if "__pycache__" not in p.parts)


def _forbidden_violations(
    mod_name: str,
    source: str,
    *,
    forbidden: frozenset[str],
    is_init: bool = False,
) -> list[str]:
    return [
        f"{mod_name} -> {target}"
        for target in _extract_imported_modules(mod_name, source, is_init=is_init)
        if _is_forbidden(target, forbidden)
    ]


def _service_forbidden_violations(
    mod_name: str, source: str, *, is_init: bool = False
) -> list[str]:
    return _forbidden_violations(
        mod_name,
        source,
        forbidden=FORBIDDEN_IN_SERVICE,
        is_init=is_init,
    )


def test_nomos_packages_have_no_nat_imports() -> None:
    assert not _LEGACY_NAT_DIR.exists(), "legacy nomos/nat/ directory must be removed"
    files = _package_files(NOMOS_DIR)
    assert _package_files(SERVICE_DIR), "nomos/service/ must contain Python modules"
    assert _package_files(MCP_SERVER_DIR), "nomos/mcp_server/ must contain Python modules"
    violations: list[str] = []
    for path in files:
        mod_name = _module_name(path)
        violations.extend(
            _forbidden_violations(
                mod_name,
                path.read_text(encoding="utf-8"),
                forbidden=FORBIDDEN_NAT_IMPORTS,
                is_init=path.name == "__init__.py",
            )
        )
    assert not violations, f"Forbidden NAT imports in nomos/: {violations}"


def test_service_package_exists_and_has_no_forbidden_imports() -> None:
    files = _package_files(SERVICE_DIR)
    assert files, "nomos/service/ must contain Python modules"
    violations: list[str] = []
    for path in files:
        mod_name = _module_name(path)
        violations.extend(
            _service_forbidden_violations(
                mod_name,
                path.read_text(encoding="utf-8"),
                is_init=path.name == "__init__.py",
            )
        )
    assert not violations, f"Forbidden imports in nomos/service/: {violations}"


def test_architecture_gate_catches_legacy_nat_and_init_relative_imports() -> None:
    # Self-test: legacy NAT package imports must be rejected inside nomos/service/.
    assert _service_forbidden_violations(
        "nomos.service.council_service", f"from {_LEGACY_NAT_PACKAGE} import functions"
    )
    assert _service_forbidden_violations(
        "nomos.service.council_service", f"import {_LEGACY_NAT_PACKAGE}.registry"
    )
    assert _service_forbidden_violations(
        "nomos.service.council_service",
        'import importlib\nimportlib.import_module("nomos.mcp_server.main")',
    )
    assert "nomos.mcp_server.main" in _extract_imported_modules(
        "nomos.mcp_server.__main__",
        'from importlib import import_module as im\nim("nomos.mcp_server.main")',
    )
    # Self-test: __init__.py relative `.sibling` resolves inside nomos.service, not nomos.
    targets = _extract_imported_modules(
        "nomos.service", "from .schemas import AuthorizeInput", is_init=True
    )
    assert "nomos.service.schemas" in targets
    assert "nomos.schemas" not in targets


def test_lakos_levelization_strict_dag() -> None:
    files = _package_files(SERVICE_DIR) + _package_files(MCP_SERVER_DIR)
    assert files, "Expected at least nomos/service/ modules to check"

    violations: list[str] = []
    for path in files:
        mod_name = _module_name(path)
        if path.name == "__init__.py":
            # Package __init__.py files must not create hidden upward/lateral dependencies.
            for target in _extract_imported_modules(
                mod_name, path.read_text(encoding="utf-8"), is_init=True
            ):
                if target in MODULE_LEVELS or target.startswith(
                    ("nomos.service.", "nomos.mcp_server.")
                ):
                    violations.append(f"{mod_name}.__init__ -> {target} (must be dependency-free)")
            continue

        if mod_name not in MODULE_LEVELS:
            violations.append(f"Unregistered module in level map: {mod_name}")
            continue

        src_level = MODULE_LEVELS[mod_name]
        for target in _extract_imported_modules(mod_name, path.read_text(encoding="utf-8")):
            if target in MODULE_LEVELS:
                dst_level = MODULE_LEVELS[target]
                if dst_level >= src_level:
                    violations.append(
                        f"{mod_name} (L{src_level}) -> {target} (L{dst_level}): "
                        "must import strictly lower level"
                    )
            elif target.startswith(("nomos.service.", "nomos.mcp_server.")):
                # Sub-attribute import like `from nomos.service.schemas import AuthorizeInput`
                # yields both `nomos.service.schemas` and `nomos.service.schemas.AuthorizeInput`.
                parent = ".".join(target.split(".")[:3])
                if parent in MODULE_LEVELS:
                    dst_level = MODULE_LEVELS[parent]
                    if dst_level >= src_level:
                        violations.append(
                            f"{mod_name} (L{src_level}) -> {parent} (L{dst_level}): "
                            "must import strictly lower level"
                        )

    assert not violations, "Lakos levelization violations:\n" + "\n".join(violations)
