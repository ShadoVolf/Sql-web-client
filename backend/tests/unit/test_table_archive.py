"""Тесты API записи структуры таблиц в таблицу БД (Этап 30: архив)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def _prepare_source(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE people (
                id INTEGER PRIMARY KEY,
                email TEXT NOT NULL,
                name TEXT
            );
            INSERT INTO people (id, email, name) VALUES (1, 'a@b.c', 'Ann');
            INSERT INTO people (id, email, name) VALUES (2, 'd@e.f', 'Bob');
            CREATE TABLE dict (
                code INTEGER PRIMARY KEY,
                title TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def _prepare_target(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        # аналог sql_db_tables: ID - автоинкремент, Name/Create/Data
        conn.executescript(
            """
            CREATE TABLE sql_db_tables (
                ID INTEGER PRIMARY KEY AUTOINCREMENT,
                Name TEXT,
                "Create" TEXT,
                Data TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    _prepare_source(source)
    _prepare_target(target)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        created_source = test_client.post(
            "/api/connections",
            json={"name": "source", "kind": "sqlite", "params": {"file_path": str(source)}},
        )
        assert created_source.status_code == 201
        test_client.source_id = created_source.json()["id"]
        created_target = test_client.post(
            "/api/connections",
            json={"name": "target", "kind": "sqlite", "params": {"file_path": str(target)}},
        )
        assert created_target.status_code == 201
        test_client.target_id = created_target.json()["id"]
        yield test_client
    get_settings.cache_clear()


def _read_archive(client: TestClient, table: str = "sql_db_tables"):
    rows = client.post(
        f"/api/connections/{client.target_id}/rows",
        json={"table": table, "database": "main", "page": 1, "page_size": 100},
    )
    assert rows.status_code == 200
    return rows.json()["rows"]


def test_archive_saves_structure_and_data_cross_db(client: TestClient) -> None:
    response = client.post(
        "/api/table-archive/save",
        json={
            "sources": [
                {
                    "connection_id": client.source_id,
                    "database": "main",
                    "table": "people",
                    "include_data": True,
                }
            ],
            "target": {
                "connection_id": client.target_id,
                "database": "main",
                "table": "sql_db_tables",
                "mode": "append",
            },
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["inserted"] == 1
    assert body["archived"][0]["data_rows"] == 2

    rows = _read_archive(client)
    assert len(rows) == 1
    row = rows[0]
    assert row["Name"] == "people"
    assert "CREATE TABLE" in row["Create"]
    assert "INSERT INTO people" in row["Data"]
    assert row["Data"].count("INSERT INTO") == 2


def test_archive_without_data_leaves_data_empty(client: TestClient) -> None:
    response = client.post(
        "/api/table-archive/save",
        json={
            "sources": [
                {
                    "connection_id": client.source_id,
                    "database": "main",
                    "table": "dict",
                    "include_data": False,
                }
            ],
            "target": {
                "connection_id": client.target_id,
                "database": "main",
                "table": "sql_db_tables",
                "mode": "append",
            },
        },
    )
    assert response.status_code == 200
    assert response.json()["archived"][0]["data_rows"] == 0

    rows = _read_archive(client)
    assert rows[0]["Data"] == ""


def test_archive_multiple_tables_and_replace_mode(client: TestClient) -> None:
    payload = {
        "sources": [
            {"connection_id": client.source_id, "database": "main", "table": "people"},
            {"connection_id": client.source_id, "database": "main", "table": "dict"},
        ],
        "target": {
            "connection_id": client.target_id,
            "database": "main",
            "table": "sql_db_tables",
            "mode": "append",
        },
    }
    first = client.post("/api/table-archive/save", json=payload)
    assert first.status_code == 200
    assert first.json()["inserted"] == 2
    assert len(_read_archive(client)) == 2

    # повторная запись тех же таблиц в режиме replace не дублирует строки
    payload["target"]["mode"] = "replace"
    second = client.post("/api/table-archive/save", json=payload)
    assert second.status_code == 200
    body = second.json()
    assert body["inserted"] == 2
    assert body["deleted"] == 2
    assert len(_read_archive(client)) == 2


def test_archive_auto_creates_target_table(client: TestClient) -> None:
    response = client.post(
        "/api/table-archive/save",
        json={
            "sources": [
                {"connection_id": client.source_id, "database": "main", "table": "dict"}
            ],
            "target": {
                "connection_id": client.target_id,
                "database": "main",
                "table": "sql_db_tables_new",
                "mode": "append",
                "auto_create": True,
            },
        },
    )
    assert response.status_code == 200
    rows = _read_archive(client, "sql_db_tables_new")
    assert len(rows) == 1
    assert rows[0]["Name"] == "dict"


def test_archive_without_auto_create_missing_table_fails(client: TestClient) -> None:
    response = client.post(
        "/api/table-archive/save",
        json={
            "sources": [
                {"connection_id": client.source_id, "database": "main", "table": "dict"}
            ],
            "target": {
                "connection_id": client.target_id,
                "database": "main",
                "table": "missing_archive",
                "mode": "append",
                "auto_create": False,
            },
        },
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "table_not_found"


def test_archive_rejects_incompatible_target(client: TestClient, tmp_path: Path) -> None:
    # таблица приёмника без нужных колонок
    conn = sqlite3.connect(tmp_path / "target.db")
    try:
        conn.execute("CREATE TABLE bad_shape (ID INTEGER PRIMARY KEY, Foo TEXT)")
        conn.commit()
    finally:
        conn.close()
    response = client.post(
        "/api/table-archive/save",
        json={
            "sources": [
                {"connection_id": client.source_id, "database": "main", "table": "dict"}
            ],
            "target": {
                "connection_id": client.target_id,
                "database": "main",
                "table": "bad_shape",
                "mode": "append",
                "auto_create": False,
            },
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_archive_table"


def test_archive_unknown_source_table(client: TestClient) -> None:
    response = client.post(
        "/api/table-archive/save",
        json={
            "sources": [
                {"connection_id": client.source_id, "database": "main", "table": "missing"}
            ],
            "target": {
                "connection_id": client.target_id,
                "database": "main",
                "table": "sql_db_tables",
                "mode": "append",
            },
        },
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "table_not_found"
