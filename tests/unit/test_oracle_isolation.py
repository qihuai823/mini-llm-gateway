"""The oracle is only useful if it is genuinely independent of the code it checks."""

from __future__ import annotations

import ast
from pathlib import Path

ORACLE = Path(__file__).resolve().parents[2] / "scripts" / "eval" / "oracle.py"


def tree() -> ast.Module:
    return ast.parse(ORACLE.read_text(encoding="utf-8"))


def imported_modules(module: ast.Module) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def referenced_names(module: ast.Module) -> set[str]:
    """Only real code references; docstrings and comments are allowed to mention the gateway."""
    names: set[str] = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names.add(node.func.id)
    return names


def test_oracle_does_not_import_the_gateway() -> None:
    forbidden = {name for name in imported_modules(tree()) if name == "app" or name.startswith("app.")}
    assert not forbidden, f"oracle must not depend on the code it verifies: {sorted(forbidden)}"


def test_oracle_does_not_call_gateway_pricing() -> None:
    used = referenced_names(tree())
    for marker in ("compute_cost_micros", "estimate_reserve_micros", "billable_split"):
        assert marker not in used, f"oracle calls gateway pricing helper: {marker}"
