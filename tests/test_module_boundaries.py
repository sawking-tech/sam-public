"""AST guard-тест границ модулей SAM (#27): защита от деградации связности и циклов импорта."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SAM_PACKAGES = frozenset({"common", "gateway", "cortex", "memory", "workflow_engine", "supervisor", "voice", "radar", "mcp"})
MIGRATED_LEAF_MODULES = frozenset({"env", "access", "privilege_key", "secret_mask", "app_tools", "speech_meta"})
# Храповик (ratchet) на срок жизни sys.modules-алиасов в gateway/: число не может расти, только уменьшаться до 0
LEGACY_LEAF_TESTS_CEILING = 32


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


def test_common_package_has_zero_sam_dependencies():
    violations = []
    for rel, line, target in _iter_imports(REPO_ROOT / "common"):
        top = target.split(".", 1)[0]
        if top in SAM_PACKAGES and top != "common":
            violations.append(f"{rel}:{line} -> {target}")
    assert violations == [], f"common/ должен оставаться чистым leaf-пакетом: {violations}"


def test_gateway_has_no_imports_from_voice_cycle_eliminated():
    violations = []
    for rel, line, target in _iter_imports(REPO_ROOT / "gateway"):
        if target == "voice" or target.startswith("voice."):
            violations.append(f"{rel}:{line} -> {target}")
    assert violations == [], f"Цикл gateway -> voice запрещён (#27 P0): {violations}"


@pytest.mark.parametrize("pkg", ["cortex", "radar", "voice", "mcp", "supervisor"])
def test_packages_import_leaf_utils_from_common_not_gateway(pkg):
    violations = []
    for rel, line, target in _iter_imports(REPO_ROOT / pkg):
        parts = target.split(".")
        if len(parts) >= 2 and parts[0] == "gateway" and parts[1] in MIGRATED_LEAF_MODULES:
            violations.append(f"{rel}:{line} -> {target}")
    assert violations == [], f"{pkg}/ должен импортировать leaf-утилиты из common/*: {violations}"


@pytest.mark.parametrize("pkg", ["cortex", "memory", "workflow_engine", "supervisor"])
def test_autonomous_packages_have_zero_imports_from_gateway(pkg):
    violations = []
    for rel, line, target in _iter_imports(REPO_ROOT / pkg):
        if target == "gateway" or target.startswith("gateway."):
            violations.append(f"{rel}:{line} -> {target}")
    assert violations == [], f"{pkg}/ должен быть автономен от gateway/ (#27, #47, #60): {violations}"


@pytest.mark.parametrize("pkg", ["cortex", "memory", "workflow_engine", "supervisor"])
def test_autonomous_packages_have_zero_imports_from_organs(pkg):
    local_mcp = frozenset(p.stem for p in (REPO_ROOT / "mcp").glob("*.py"))
    violations = []
    for rel, line, target in _iter_imports(REPO_ROOT / pkg):
        parts = target.split(".")
        if parts[0] in ("voice", "radar"):
            violations.append(f"{rel}:{line} -> {target}")
        elif parts[0] == "mcp" and len(parts) >= 2 and parts[1] in local_mcp:
            violations.append(f"{rel}:{line} -> {target}")
    assert violations == [], f"{pkg}/ не должен импортировать органы напрямую: {violations}"


@pytest.mark.parametrize("src_pkg, forbidden_pkg", [
    ("cortex", "supervisor"),
    ("supervisor", "cortex"),
])
def test_cortex_and_supervisor_are_mutually_independent(src_pkg: str, forbidden_pkg: str):
    """cortex/ (чистая агентная платформа) и supervisor/ (внешний Супервизор) не импортируют друг друга."""
    violations = []
    for rel, line, target in _iter_imports(REPO_ROOT / src_pkg):
        if target == forbidden_pkg or target.startswith(f"{forbidden_pkg}."):
            violations.append(f"{rel}:{line} -> {target}")
    assert violations == [], f"{src_pkg}/ не должен импортировать {forbidden_pkg}/: {violations}"


def test_legacy_leaf_alias_imports_in_tests_do_not_grow():
    """Храповик: новые тесты должны импортировать из common.*, а не через sys.modules-алиасы gateway.*."""
    hits = []
    for rel, line, target in _iter_imports(REPO_ROOT / "tests"):
        parts = target.split(".")
        if len(parts) >= 2 and parts[0] == "gateway" and parts[1] in MIGRATED_LEAF_MODULES:
            hits.append(f"{rel}:{line} -> {target}")
    assert len(hits) <= LEGACY_LEAF_TESTS_CEILING, (
        f"Число устаревших импортов gateway.<leaf> в tests/ выросло ({len(hits)} > {LEGACY_LEAF_TESTS_CEILING}). "
        f"Импортируйте из common.*: {hits}"
    )
