"""Migration timeouts in alembic/env.py: env parsing/validation, and SET LOCAL on PostgreSQL only.

alembic/env.py runs migrations when it is imported, so it cannot be imported here. Instead the
private helpers (names starting with "_") are lifted out of its source with ast and run in a small
namespace. No database is touched: the connection is a fake that records the SQL it is given.
"""

import ast
import logging
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

ENV_PY = Path(__file__).resolve().parents[1] / "alembic" / "env.py"


def _load_helpers() -> dict:
    tree = ast.parse(ENV_PY.read_text(encoding="utf-8"))
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("_"):
            keep.append(node)
        elif isinstance(node, ast.Assign) and all(
            isinstance(t, ast.Name) and t.id.startswith("_") for t in node.targets
        ):
            keep.append(node)
    namespace = {"os": os, "re": re, "logging": logging}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(ENV_PY), "exec"), namespace)
    return namespace


H = _load_helpers()


class FakeConnection:
    def __init__(self, dialect_name: str):
        self.dialect = SimpleNamespace(name=dialect_name)
        self.sql: list[str] = []

    def exec_driver_sql(self, statement):
        self.sql.append(statement)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("MIGRATION_LOCK_TIMEOUT", raising=False)
    monkeypatch.delenv("MIGRATION_STATEMENT_TIMEOUT", raising=False)


def test_defaults_when_unset_or_blank(monkeypatch):
    assert H["_timeout_setting"]("MIGRATION_LOCK_TIMEOUT", "5s") == "5s"
    monkeypatch.setenv("MIGRATION_LOCK_TIMEOUT", "   ")
    assert H["_timeout_setting"]("MIGRATION_LOCK_TIMEOUT", "5s") == "5s"


@pytest.mark.parametrize("value", ["1", "3000", "500ms", "5s", "10 s", "2min", "1h", "1d", "1500us", " 7s "])
def test_valid_values_are_used(monkeypatch, value):
    monkeypatch.setenv("MIGRATION_STATEMENT_TIMEOUT", value)
    assert H["_timeout_setting"]("MIGRATION_STATEMENT_TIMEOUT", "60s") == value.strip()


@pytest.mark.parametrize("value", [
    "0", "0s", "-5", "-5s", "05s", "1.5s", "5 seconds", "5S", "abc", "5sec", "999us",
    "5s'; DROP TABLE users; --", "5s; SET ROLE x", "30d", "99999999999",
])
def test_invalid_values_fall_back_with_warning(monkeypatch, caplog, value):
    monkeypatch.setenv("MIGRATION_LOCK_TIMEOUT", value)
    with caplog.at_level(logging.WARNING, logger="alembic.env"):
        assert H["_timeout_setting"]("MIGRATION_LOCK_TIMEOUT", "5s") == "5s"
    assert any("MIGRATION_LOCK_TIMEOUT" in r.getMessage() for r in caplog.records)


def test_not_applied_on_sqlite(monkeypatch):
    monkeypatch.setenv("MIGRATION_LOCK_TIMEOUT", "1s")
    conn = FakeConnection("sqlite")
    H["_apply_migration_timeouts"](conn)
    assert conn.sql == []


def test_postgres_gets_set_local_defaults():
    conn = FakeConnection("postgresql")
    H["_apply_migration_timeouts"](conn)
    assert conn.sql == ["SET LOCAL lock_timeout = '5s'", "SET LOCAL statement_timeout = '60s'"]


def test_postgres_uses_env_overrides_and_only_set_local(monkeypatch):
    monkeypatch.setenv("MIGRATION_LOCK_TIMEOUT", "2s")
    monkeypatch.setenv("MIGRATION_STATEMENT_TIMEOUT", "10min")
    conn = FakeConnection("postgresql")
    H["_apply_migration_timeouts"](conn)
    assert conn.sql == ["SET LOCAL lock_timeout = '2s'", "SET LOCAL statement_timeout = '10min'"]
    # never session-, role- or database-wide
    for statement in conn.sql:
        assert statement.startswith("SET LOCAL ")
        assert "ALTER" not in statement.upper()


def test_env_py_calls_helper_inside_the_migration_transaction():
    source = ENV_PY.read_text(encoding="utf-8")
    assert re.search(
        r"with context\.begin_transaction\(\):\s*\n\s*_apply_migration_timeouts\(connection\)\s*\n\s*context\.run_migrations\(\)",
        source,
    )
