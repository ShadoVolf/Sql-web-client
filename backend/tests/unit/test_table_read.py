"""Тесты API чтения таблицы: пагинация, сортировка, фильтры, поиск (P2.1)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.adapters.base import ConnectionConfig
from app.db.adapters.sqlite import SQLiteAdapter
from app.main import create_app
from app.models.tables import ColumnFilter
from app.services.sql_dialect import build_select_sql, quote_ident
from app.services.tables import read_table


def _prepare(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE people (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                age INTEGER,
                city TEXT
            );
            """
        )
        rows = [
            (1, "Alice", 30, "Moscow"),
            (2, "Bob", 25, "Kazan"),
            (3, "Carol", 30, "Moscow"),
            (4, "Dave", 41, "Omsk"),
            (5, "Eve", 22, "Kazan"),
        ]
        conn.executemany("INSERT INTO people (id, name, age, city) VALUES (?, ?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "people.db"
    _prepare(target)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/connections",
            json={"name": "people", "kind": "sqlite", "params": {"file_path": str(target)}},
        )
        assert created.status_code == 201
        test_client.connection_id = created.json()["id"]
        yield test_client
    get_settings.cache_clear()


def test_pagination_total_and_sort(client: TestClient) -> None:
    conn_id = client.connection_id
    first = client.post(
        f"/api/connections/{conn_id}/rows",
        json={
            "table": "people",
            "page": 1,
            "page_size": 2,
            "sort": [{"column": "name", "direction": "asc"}],
        },
    )
    assert first.status_code == 200
    body = first.json()
    assert body["total"] == 5
    assert body["page"] == 1
    assert [row["name"] for row in body["rows"]] == ["Alice", "Bob"]
    assert body["primary_key"] == ["id"]
    assert [column["name"] for column in body["columns"]] == ["id", "name", "age", "city"]

    second = client.get(
        f"/api/connections/{conn_id}/rows",
        params={"table": "people", "page": 2, "page_size": 2, "sort": "name:desc"},
    )
    assert second.status_code == 200
    assert [row["name"] for row in second.json()["rows"]] == ["Carol", "Bob"]


def test_column_filters_and_search(client: TestClient) -> None:
    conn_id = client.connection_id
    filtered = client.post(
        f"/api/connections/{conn_id}/rows",
        json={
            "table": "people",
            "filters": [
                {"column": "city", "op": "eq", "value": "Moscow"},
                {"column": "age", "op": "gte", "value": 30},
            ],
            "sort": [{"column": "id", "direction": "asc"}],
        },
    )
    assert filtered.status_code == 200
    body = filtered.json()
    assert body["total"] == 2
    assert [row["name"] for row in body["rows"]] == ["Alice", "Carol"]

    searched = client.post(
        f"/api/connections/{conn_id}/rows",
        json={"table": "people", "search": "kaz"},
    )
    assert searched.status_code == 200
    names = {row["name"] for row in searched.json()["rows"]}
    assert names == {"Bob", "Eve"}
    assert searched.json()["total"] == 2


def test_unknown_table_and_column(client: TestClient) -> None:
    conn_id = client.connection_id
    missing = client.post(
        f"/api/connections/{conn_id}/rows",
        json={"table": "absent"},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "table_not_found"

    bad_column = client.post(
        f"/api/connections/{conn_id}/rows",
        json={"table": "people", "sort": [{"column": "nope", "direction": "asc"}]},
    )
    assert bad_column.status_code == 400
    assert bad_column.json()["error"]["code"] == "invalid_column"


def test_read_table_like_filters_survive_special_characters() -> None:
    """Регрессия: %, _ и \\ в значениях фильтров не ломают SQL и не расширяют шаблон."""
    adapter = SQLiteAdapter(ConnectionConfig(kind="sqlite", database=":memory:"))
    adapter.connect()
    conn = adapter._conn
    conn.execute('CREATE TABLE items ("id" INTEGER PRIMARY KEY, "title" TEXT)')
    conn.executemany(
        "INSERT INTO items (title) VALUES (?)",
        [("100% готово",), ("a_b",), ("back\\slash",), ("просто строка",)],
    )

    def titles(op: str, value: str) -> list[str]:
        page = read_table(
            adapter,
            kind="sqlite",
            table="items",
            filters=[ColumnFilter(column="title", op=op, value=value)],
        )
        return [row["title"] for row in page.rows]

    # % в значении не должен совпадать со всеми строками
    assert titles("contains", "100%") == ["100% готово"]
    # _ в значении не выступает одиночным wildcard
    assert titles("contains", "a_b") == ["a_b"]
    # бэкслеш в значении ищется буквально, запрос не падает
    assert titles("contains", "back\\") == ["back\\slash"]
    assert titles("starts", "back\\") == ["back\\slash"]

    # полнотекстовый поиск с тем же шаблоном
    page = read_table(adapter, kind="sqlite", table="items", search="back\\")
    assert [row["title"] for row in page.rows] == ["back\\slash"]


def test_dialect_select_shapes() -> None:
    sqlite_sql = build_select_sql(
        "sqlite",
        '"main"."people"',
        ["id", "name"],
        ['"city" = ?'],
        ["Moscow"],
        [("name", "desc")],
        limit=10,
        offset=20,
    )
    assert 'FROM "main"."people"' in sqlite_sql.sql
    assert "ORDER BY" in sqlite_sql.sql and "DESC" in sqlite_sql.sql
    assert sqlite_sql.sql.endswith("LIMIT ? OFFSET ?")
    assert sqlite_sql.params == ["Moscow", 10, 20]

    mssql_sql = build_select_sql(
        "mssql",
        "[dbo].[people]",
        ["id"],
        [],
        [],
        [],
        limit=5,
        offset=0,
    )
    assert "OFFSET ? ROWS FETCH NEXT ? ROWS ONLY" in mssql_sql.sql
    assert "ORDER BY" in mssql_sql.sql
    assert quote_ident("mysql", "a`b") == "`a``b`"
