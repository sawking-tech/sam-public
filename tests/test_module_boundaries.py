"""AST guard-тест границ модулей SAM (#27): защита от деградации связности и циклов импорта."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SAM_PACKAGES = frozenset({"shared", "gateway", "cortex", "voice", "radar", "mcp"})
MIGRATED_LEAF_MODULES = frozenset({"env", "access", "privilege_key", "secret_mask", "app_tools"})


def _iter_imports(pkg_dir: Path):
    for py in sorted(pkg_dir.rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        rel = py.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    yield rel, node.lineno, alias.name
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                yield rel, node.lineno, node.module
                for alias in node.names:
                    yield rel, node.lineno, f"{node.module}.{alias.name}"


def test_shared_package_has_zero_sam_dependencies():
    violations = []
    for rel, line, target in _iter_imports(REPO_ROOT / "shared"):
        top = target.split(".", 1)[0]
        if top in SAM_PACKAGES and top != "shared":
            violations.append(f"{rel}:{line} -> {target}")
    assert violations == [], f"shared/ должен оставаться чистым leaf-пакетом: {violations}"


def test_gateway_has_no_imports_from_voice_cycle_eliminated():
    violations = []
    for rel, line, target in _iter_imports(REPO_ROOT / "gateway"):
        if target == "voice" or target.startswith("voice."):
            violations.append(f"{rel}:{line} -> {target}")
    assert violations == [], f"Цикл gateway -> voice запрещён (#27 P0): {violations}"


@pytest.mark.parametrize("pkg", ["cortex", "radar", "voice", "mcp"])
def test_packages_import_leaf_utils_from_shared_not_gateway(pkg):
    violations = []
    for rel, line, target in _iter_imports(REPO_ROOT / pkg):
        parts = target.split(".")
        if len(parts) >= 2 and parts[0] == "gateway" and parts[1] in MIGRATED_LEAF_MODULES:
            violations.append(f"{rel}:{line} -> {target}")
    assert violations == [], f"{pkg}/ должен импортировать leaf-утилиты из shared/*: {violations}"
