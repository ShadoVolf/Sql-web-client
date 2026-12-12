"""Тесты API создания таблиц из визуального редактора колонок (Этап 23)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "target.db"
    conn = sqlite3.connect(target)
    try:
        conn.executescript("CREATE TABLE existing (id INTEGER PRIMARY KEY);")
        conn.commit()
    finally:
        conn.close()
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


def _table_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {row[0] for row in rows}
    finally:
        conn.close()


def test_create_table_basic(client: TestClient, tmp_path: Path) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/create-table",
        json={
            "table": "orders",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True, "autoincrement": True},
                {
                    "name": "code",
                    "base_type": "varchar",
                    "length": 32,
                    "nullable": False,
                    "unique": True,
                },
                {
                    "name": "amount",
                    "base_type": "decimal",
                    "precision": 12,
                    "scale": 2,
                    "default": "0",
                },
                {"name": "note", "base_type": "text", "default": "no note"},
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["table"] == "orders"
    assert "CREATE TABLE" in body["ddl"]
    assert "PRIMARY KEY" in body["ddl"]

    # структура созданной таблицы читается обычным эндпоинтом structure
    structure = client.get(
        f"/api/connections/{client.connection_id}/structure",
        params={"table": "orders", "database": "main"},
    )
    assert structure.status_code == 200
    columns = {column["name"]: column for column in structure.json()["columns"]}
    assert set(columns) == {"id", "code", "amount", "note"}
    assert structure.json()["primary_key"] == ["id"]


def test_create_table_rejects_duplicate_name(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/create-table",
        json={
            "table": "existing",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
            ],
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "table_already_exists"


def test_create_table_requires_primary_key(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/create-table",
        json={
            "table": "nokey",
            "database": "main",
            "columns": [
                {"name": "value", "base_type": "text"},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "missing_primary_key"


def test_create_table_rejects_duplicate_columns(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/create-table",
        json={
            "table": "dupcols",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {"name": "ID", "base_type": "text"},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "duplicate_column"


def test_create_table_rejects_autoincrement_on_text(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/create-table",
        json={
            "table": "badai",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "text", "primary_key": True, "autoincrement": True},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_column_flags"


def test_create_table_rejects_unknown_type(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/create-table",
        json={
            "table": "badtype",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "superint", "primary_key": True},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_column_type"


def test_create_table_rejects_injection_through_default(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/create-table",
        json={
            "table": "inj",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
                {
                    "name": "payload",
                    "base_type": "text",
                    "default": "x'); DROP TABLE inj;--",
                },
            ],
        },
    )
    assert response.status_code == 200
    ddl = response.json()["ddl"]
    # литерал сохраняется как экранированная строка, не как SQL
    assert ddl.count("DROP TABLE") == 0 or "''" in ddl
    # и executescript на памяти не удаляет другие таблицы
    import sqlite3 as sq

    conn = sq.connect(":memory:")
    conn.execute("CREATE TABLE other (x INT)")
    conn.executescript(ddl.replace('"main".', ""))
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='other'").fetchone()[0] == 1


def test_create_table_rejects_injection_through_name(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/create-table",
        json={
            "table": "t; DROP TABLE existing;--",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_table"


def test_read_only_connection_rejected(client: TestClient) -> None:
    readonly = client.post(
        "/api/connections",
        json={
            "name": "designer-ro",
            "kind": "sqlite",
            "params": {"file_path": str(client.app.state and "")},
            "read_only": True,
        },
    )
    # создаем отдельное подключение к тому же файлу с read_only
    if readonly.status_code != 201:
        # путь к файлу возьмем из первого подключения
        sources = client.get("/api/connections").json()
        first = next(item for item in sources if item["name"] == "designer")
        readonly = client.post(
            "/api/connections",
            json={
                "name": "designer-ro",
                "kind": "sqlite",
                "params": {"file_path": first["params"]["file_path"]},
                "read_only": True,
            },
        )
    assert readonly.status_code == 201
    ro_id = readonly.json()["id"]
    response = client.post(
        f"/api/connections/{ro_id}/create-table",
        json={
            "table": "ro_test",
            "database": "main",
            "columns": [
                {"name": "id", "base_type": "int", "primary_key": True},
            ],
        },
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "read_only_violation"
