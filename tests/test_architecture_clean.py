"""Enforce the refactored SpireMind package DAG and forbid deleted legacy modules."""

from __future__ import annotations

import ast
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "spiremind"

REMOVED_TOP_PACKAGES = {
    "core",
    "decision",
    "application",
    "adapters",
    "learning",
    "evaluation",
    "bootstrap",
}

ALLOWED_LAYER_DEPS: dict[str, set[str]] = {
    "config": {"config"},
    "domain": {"domain"},
    "knowledge": {"domain", "knowledge"},
    "bridge": {"config", "domain", "bridge"},
    "llm": {"config", "domain", "llm"},
    "storage": {"config", "domain", "storage"},
    "agent": {"config", "domain", "knowledge", "bridge", "llm", "storage", "agent"},
    "server": {"config", "domain", "bridge", "llm", "storage", "agent", "server", "__init__"},
    "cli": {"config", "domain", "bridge", "llm", "storage", "agent", "server", "cli", "__init__"},
    "__main__": {"cli"},
    "__init__": {"__init__"},
}


def _layer_for(path: Path) -> str:
    rel = path.relative_to(SRC_ROOT)
    stem = rel.parts[0]
    if stem.endswith(".py"):
        return stem[:-3]
    return stem


def _module_for(path: Path) -> str:
    parts = path.relative_to(SRC_ROOT).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(("spiremind", *parts))


def _imports(node: ast.AST, package: str, modules: dict[str, Path]) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level:
            module = resolve_name("." * node.level + module, package)
        return [
            f"{module}.{alias.name}" if f"{module}.{alias.name}" in modules else module
            for alias in node.names
        ]
    return []


def test_source_tree_is_slim_and_follows_acyclic_layer_boundaries() -> None:
    py_files = sorted(SRC_ROOT.rglob("*.py"))
    non_init = [path for path in py_files if path.name not in {"__init__.py", "__main__.py"}]
    assert len(non_init) <= 26
    assert len(py_files) <= 34

    modules = {_module_for(path): path for path in py_files}
    graph: dict[str, set[str]] = {}
    for module, py_file in modules.items():
        layer = _layer_for(py_file)
        assert layer not in REMOVED_TOP_PACKAGES, f"Obsolete module still present: {py_file}"
        allowed = ALLOWED_LAYER_DEPS[layer]
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source)
        assert py_file.name != "context.py"
        assert "# --- from" not in source
        if py_file == SRC_ROOT / "domain" / "__init__.py":
            assert not any(isinstance(node, (ast.ImportFrom, ast.Import)) for node in ast.walk(tree))
        type_only = {
            child
            for node in ast.walk(tree)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
            for statement in node.body
            for child in ast.walk(statement)
        }
        package = module if py_file.name == "__init__.py" else module.rsplit(".", 1)[0]
        graph[module] = set()
        for node in ast.walk(tree):
            for target in _imports(node, package, modules):
                if target != "spiremind" and not target.startswith("spiremind."):
                    continue
                target_mod = target.split(".")[1] if "." in target else "__init__"
                assert target_mod not in REMOVED_TOP_PACKAGES, (
                    f"{py_file.name} imports removed package {target_mod}"
                )
                assert target_mod in allowed, (
                    f"Layer violation in {py_file.relative_to(SRC_ROOT)}: {layer} -> {target_mod}"
                )
                if target in modules and node not in type_only:
                    graph[module].add(target)
    tuple(TopologicalSorter(graph).static_order())
