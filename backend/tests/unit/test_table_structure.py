"""Тесты API структуры таблицы: колонки, ключ, индексы, DDL (P2.4)."""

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
                email TEXT NOT NULL UNIQUE,
                name TEXT DEFAULT 'guest'
            );
            CREATE INDEX idx_people_name ON people (name);
            """
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "struct.db"
    _prepare(target)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/connections",
            json={"name": "struct", "kind": "sqlite", "params": {"file_path": str(target)}},
        )
        assert created.status_code == 201
        test_client.connection_id = created.json()["id"]
        yield test_client
    get_settings.cache_clear()


def test_structure_returns_columns_key_indexes_and_ddl(client: TestClient) -> None:
    response = client.get(
        f"/api/connections/{client.connection_id}/structure",
        params={"table": "people", "database": "main"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["table"] == "people"
    assert body["schema_name"] == "main"
    assert [column["name"] for column in body["columns"]] == ["id", "email", "name"]
    email = next(column for column in body["columns"] if column["name"] == "email")
    assert email["nullable"] is False
    assert email["data_type"].upper().startswith("TEXT")
    name = next(column for column in body["columns"] if column["name"] == "name")
    assert name["default"] is not None
    assert body["primary_key"] == ["id"]
    index_names = {index["name"] for index in body["indexes"]}
    assert "idx_people_name" in index_names
    assert "CREATE TABLE" in body["ddl"].upper()
    assert "idx_people_name" in body["ddl"]
    assert "email" in body["ddl"]


def test_structure_unknown_table(client: TestClient) -> None:
    response = client.get(
        f"/api/connections/{client.connection_id}/structure",
        params={"table": "missing"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "table_not_found"
