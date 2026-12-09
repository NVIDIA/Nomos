# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mechanical Lakos levelization gate for nomos/service and nomos/mcp_server."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICE_DIR = REPO_ROOT / "nomos" / "service"
MCP_SERVER_DIR = REPO_ROOT / "nomos" / "mcp_server"

MODULE_LEVELS: dict[str, int] = {
    # Level 5: Transport-neutral service contracts & pure helpers
    "nomos.service.errors": 5,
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
    "nomos.mcp_server.delivery_trace": 8,
    # Level 9: MCP tool dispatch
    "nomos.mcp_server.tools": 9,
    # Level 10: Compatibility routes
    "nomos.mcp_server.debug_routes": 10,
    # Level 11: ASGI app factory
    "nomos.mcp_server.app": 11,
    # Level 12: Uvicorn CLI entrypoint
    "nomos.mcp_server.main": 12,
    "nomos.mcp_server.__main__": 12,
}

FORBIDDEN_IN_SERVICE: frozenset[str] = frozenset(
    {
        "nat",
        "nvidia_nat",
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


def _resolve_import_from(current_module: str, node: ast.ImportFrom) -> list[str]:
    if node.level == 0:
        base = node.module or ""
        targets = [base] if base else []
        for alias in node.names:
            if alias.name == "*":
                continue
            targets.append(f"{base}.{alias.name}" if base else alias.name)
        return targets

    # Relative import: strip `node.level` segments from package/module path.
    pkg_parts = current_module.split(".")
    # If current_module is a module (not __init__), package is parent.
    # Both service/*.py and mcp_server/*.py are non-__init__ modules when checked below.
    if node.level > len(pkg_parts):
        return []
    anchor = pkg_parts[: len(pkg_parts) - node.level]
    if node.module:
        anchor = [*anchor, *node.module.split(".")]
    base = ".".join(anchor)
    targets = [base] if base else []
    for alias in node.names:
        if alias.name == "*":
            continue
        targets.append(f"{base}.{alias.name}" if base else alias.name)
    return targets


def _extract_imported_modules(current_module: str, source: str) -> list[str]:
    tree = ast.parse(source, filename=current_module)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            imported.extend(_resolve_import_from(current_module, node))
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


def test_service_package_exists_and_has_no_forbidden_imports() -> None:
    files = _package_files(SERVICE_DIR)
    assert files, "nomos/service/ must contain Python modules"
    violations: list[str] = []
    for path in files:
        mod_name = _module_name(path)
        for target in _extract_imported_modules(mod_name, path.read_text(encoding="utf-8")):
            if _is_forbidden(target, FORBIDDEN_IN_SERVICE):
                violations.append(f"{mod_name} -> {target}")
    assert not violations, f"Forbidden imports in nomos/service/: {violations}"


def test_lakos_levelization_strict_dag() -> None:
    files = _package_files(SERVICE_DIR) + _package_files(MCP_SERVER_DIR)
    assert files, "Expected at least nomos/service/ modules to check"

    violations: list[str] = []
    for path in files:
        mod_name = _module_name(path)
        if path.name == "__init__.py":
            # Package __init__.py files must not create hidden upward/lateral dependencies.
            for target in _extract_imported_modules(mod_name, path.read_text(encoding="utf-8")):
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
