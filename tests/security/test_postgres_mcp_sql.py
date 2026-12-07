"""The postgres MCP server must bind table names, never interpolate them into SQL."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from nakama_kun.mcp.servers import postgres

INJECTION = "users'; DROP TABLE orders; --"


@pytest.fixture
def mock_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "mock.db"
    monkeypatch.setenv("POSTGRES_MOCK", "true")
    monkeypatch.setenv("POSTGRES_SQLITE_PATH", str(db))
    return db


def test_mock_describe_binds_the_table_name(mock_db: Path) -> None:
    conn = sqlite3.connect(mock_db)
    conn.execute('CREATE TABLE "odd) name" (id INTEGER PRIMARY KEY, label TEXT)')
    conn.commit()
    conn.close()

    # Interpolated into PRAGMA table_info(...) this name is a syntax error.
    out = postgres.postgres_describe_table("odd) name")
    assert "Column: label - Type: TEXT" in out
    assert "Column: id - Type: INTEGER (PK: True)" in out


def test_mock_describe_does_not_execute_injected_sql(mock_db: Path) -> None:
    out = postgres.postgres_describe_table("users); DROP TABLE orders; --")
    assert "not found" in out
    tables = postgres.postgres_list_tables().splitlines()
    assert "orders" in tables


def test_postgres_describe_passes_table_name_as_a_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_run_query(query: str, params: tuple[str, ...] = ()) -> str:
        seen["query"], seen["params"] = query, params
        return "ok"

    monkeypatch.setattr(postgres, "_is_mock", lambda: False)
    monkeypatch.setattr(postgres, "_run_query", fake_run_query)

    assert postgres.postgres_describe_table(INJECTION) == "ok"
    assert INJECTION not in seen["query"]
    assert "DROP" not in seen["query"]
    assert "%s" in seen["query"]
    assert seen["params"] == (INJECTION,)
