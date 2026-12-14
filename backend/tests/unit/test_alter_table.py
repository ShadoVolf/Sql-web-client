"""Тесты API изменения структуры существующих таблиц (Этап 29: дизайнер)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def _prepare(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE people (
                id INTEGER PRIMARY KEY,
                email TEXT NOT NULL,
                name TEXT DEFAULT 'guest'
            );
            INSERT INTO people (id, email, name) VALUES (1, 'a@b.c', 'Ann');
            INSERT INTO people (id, email, name) VALUES (2, 'd@e.f', 'Bob');
            CREATE TABLE nopk (
                a TEXT,
                b TEXT
            );
            INSERT INTO nopk (a, b) VALUES ('x', 'y');
            """
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "designer.db"
    _prepare(target)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/connections",
            json={"name": "designer", "kind": "sqlite", "params": {"file_path": str(target)}},
        )
        assert created.status_code == 201
        test_client.connection_id = created.json()["id"]
        yield test_client
    get_settings.cache_clear()


def _structure(client: TestClient, table: str):
    response = client.get(
        f"/api/connections/{client.connection_id}/structure",
        params={"table": table, "database": "main"},
    )
    assert response.status_code == 200
    return response.json()


def test_alter_table_adds_column_with_data_kept(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "people",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {"name": "email", "base_type": "text", "nullable": False},
                {"name": "name", "base_type": "text"},
                {"name": "age", "base_type": "int", "nullable": True, "default": "0"},
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["statements"]) == 1
    assert "ADD COLUMN" in body["statements"][0]

    structure = _structure(client, "people")
    names = [column["name"] for column in structure["columns"]]
    assert "age" in names

    rows = client.post(
        f"/api/connections/{client.connection_id}/rows",
        json={"table": "people", "database": "main", "page": 1, "page_size": 50},
    ).json()
    assert len(rows["rows"]) == 2  # данные не потеряны


def test_alter_table_drops_column(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "people",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {"name": "email", "base_type": "text", "nullable": False},
            ],
        },
    )
    assert response.status_code == 200
    statements = response.json()["statements"]
    assert any("DROP COLUMN" in statement for statement in statements)

    structure = _structure(client, "people")
    names = [column["name"] for column in structure["columns"]]
    assert "name" not in names


def test_alter_table_renames_table(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "people",
            "database": "main",
            "new_name": "persons",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {"name": "email", "base_type": "text", "nullable": False},
                {"name": "name", "base_type": "text"},
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["new_table"] == "persons"
    assert any("RENAME TO" in statement for statement in body["statements"])

    renamed = _structure(client, "persons")
    assert renamed["table"] == "persons"


def test_alter_table_dry_run_returns_statements_without_changes(
    client: TestClient,
) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "people",
            "database": "main",
            "dry_run": True,
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {"name": "email", "base_type": "text", "nullable": False},
                {"name": "name", "base_type": "text"},
                {"name": "extra", "base_type": "text"},
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is True
    assert any("ADD COLUMN" in statement for statement in body["statements"])

    # изменений не применено
    structure = _structure(client, "people")
    names = [column["name"] for column in structure["columns"]]
    assert "extra" not in names


def test_alter_table_no_changes_returns_empty_statements(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "people",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {"name": "email", "base_type": "text", "nullable": False},
                {"name": "name", "base_type": "text"},
            ],
        },
    )
    assert response.status_code == 200
    assert response.json()["statements"] == []


def test_alter_table_rejects_dropping_pk_column(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "people",
            "database": "main",
            "columns": [
                {"name": "email", "base_type": "text", "nullable": False, "primary_key": True},
                {"name": "name", "base_type": "text"},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "alter_not_supported"


def test_alter_table_rejects_adding_pk_column(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "people",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {"name": "email", "base_type": "text", "nullable": False},
                {"name": "name", "base_type": "text"},
                {"name": "newid", "base_type": "int", "primary_key": True},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "alter_not_supported"


def test_alter_table_rejects_type_change_on_sqlite(client: TestClient) -> None:
    # смена типа колонки (TEXT -> INTEGER) в SQLite не поддерживается ALTER-ом
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "people",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {"name": "email", "base_type": "int", "nullable": False},
                {"name": "name", "base_type": "text"},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "alter_not_supported"


def test_alter_table_rejects_not_null_without_default(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "people",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {"name": "email", "base_type": "text", "nullable": False},
                {"name": "name", "base_type": "text"},
                {"name": "req", "base_type": "text", "nullable": False},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_column_flags"


def test_alter_table_unknown_table(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "missing",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
            ],
        },
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "table_not_found"


def test_alter_table_without_pk_allowed(client: TestClient) -> None:
    # таблица без первичного ключа: ключ не требуется, но и добавить его нельзя
    response = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "nopk",
            "database": "main",
            "columns": [
                {"name": "a", "base_type": "text"},
                {"name": "b", "base_type": "text"},
                {"name": "c", "base_type": "int", "default": "0"},
            ],
        },
    )
    assert response.status_code == 200
    assert any("ADD COLUMN" in statement for statement in response.json()["statements"])

    structure = _structure(client, "nopk")
    names = [column["name"] for column in structure["columns"]]
    assert "c" in names

    # попытка назначить первичный ключ существующей колонке отклоняется
    bad = client.post(
        f"/api/connections/{client.connection_id}/alter-table",
        json={
            "table": "nopk",
            "database": "main",
            "columns": [
                {"name": "a", "base_type": "text", "primary_key": True},
                {"name": "b", "base_type": "text"},
            ],
        },
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "alter_not_supported"


def test_ddl_preview_returns_ddl_without_creating(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/ddl-preview",
        json={
            "table": "orders",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True, "autoincrement": True},
                {"name": "code", "base_type": "varchar", "length": 32, "nullable": False},
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert "CREATE TABLE" in body["ddl"]
    assert "PRIMARY KEY" in body["ddl"]

    # таблица не создана: preview ничего не выполняет
    structure = client.get(
        f"/api/connections/{client.connection_id}/structure",
        params={"table": "orders", "database": "main"},
    )
    assert structure.status_code == 404


def test_ddl_preview_validates_columns(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/ddl-preview",
        json={
            "table": "bad",
            "database": "main",
            "columns": [
                {"name": "value", "base_type": "text"},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "missing_primary_key"
