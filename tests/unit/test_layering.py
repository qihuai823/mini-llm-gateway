"""Layer rule: SQL is built in `app/store/` and nowhere else.

The tenant scope is passed by hand at every query. That only stays true if there is exactly one
place where a query can be written, so this test fails the build when a module outside `app/store/`
imports the query-building half of SQLAlchemy.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent.parent / "app"
STORE_PACKAGE = APP_ROOT / "store"

# `AsyncSession` is a type annotation, not a query. Everything else is how SQL gets built.
ALLOWED_SQLALCHEMY_IMPORTS = {"sqlalchemy.ext.asyncio"}


def app_modules() -> list[Path]:
    return sorted(path for path in APP_ROOT.rglob("*.py") if STORE_PACKAGE not in path.parents)


def violations_in(source: str) -> list[str]:
    tree = ast.parse(source)
    found: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("sqlalchemy"):
                    found.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("sqlalchemy"):
            if node.module not in ALLOWED_SQLALCHEMY_IMPORTS:
                names = ", ".join(alias.name for alias in node.names)
                found.append(f"line {node.lineno}: from {node.module} import {names}")

    return found


def violations(path: Path) -> list[str]:
    return violations_in(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", app_modules(), ids=lambda path: str(path.relative_to(APP_ROOT)))
def test_only_the_store_layer_builds_sql(path: Path) -> None:
    found = violations(path)
    assert not found, (
        f"{path.relative_to(APP_ROOT)} builds SQL directly: {found}. "
        "Move the query into app/store/ and return plain data."
    )


def test_the_store_package_itself_does_build_sql() -> None:
    """Guards against the rule passing because nothing queries anything anymore."""
    statements = [path for path in STORE_PACKAGE.rglob("*.py") if "select(" in path.read_text(encoding="utf-8")]
    assert statements, "expected at least one module under app/store/ to build a query"


def test_detector_flags_query_building_imports() -> None:
    """Without this, a broken detector would silently pass every module."""
    assert violations_in("from sqlalchemy import select\n")
    assert violations_in("from sqlalchemy.dialects.postgresql import insert\n")
    assert violations_in("import sqlalchemy\n")


def test_detector_allows_the_session_type_annotation() -> None:
    assert violations_in("from sqlalchemy.ext.asyncio import AsyncSession\n") == []
