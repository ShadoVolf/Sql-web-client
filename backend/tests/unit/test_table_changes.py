"""Тесты пакетного изменения таблицы в одной транзакции (P2.2)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def _prepare(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript("""
            CREATE TABLE items (
                id INTEGER PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                title TEXT
            );
            INSERT INTO items (id, email, title) VALUES
                (1, 'a@example.com', 'alpha'),
                (2, 'b@example.com', 'beta');
            """)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "items.db"
    _prepare(target)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/connections",
            json={
                "name": "items",
                "kind": "sqlite",
                "params": {"file_path": str(target)},
                "read_only": False,
            },
        )
        assert created.status_code == 201
        readonly = test_client.post(
            "/api/connections",
            json={
                "name": "items-ro",
                "kind": "sqlite",
                "params": {"file_path": str(target)},
                "read_only": True,
            },
        )
        assert readonly.status_code == 201
        test_client.connection_id = created.json()["id"]
        test_client.readonly_id = readonly.json()["id"]
        yield test_client
    get_settings.cache_clear()


def _titles(client: TestClient, connection_id: int) -> list[tuple[int, str, str]]:
    response = client.post(
        f"/api/connections/{connection_id}/rows",
        json={"table": "items", "page_size": 50, "sort": [{"column": "id", "direction": "asc"}]},
    )
    assert response.status_code == 200
    return [(row["id"], row["email"], row["title"]) for row in response.json()["rows"]]


def test_batch_update_insert_delete_is_atomic(client: TestClient) -> None:
    conn_id = client.connection_id
    response = client.post(
        f"/api/connections/{conn_id}/changes",
        json={
            "table": "items",
            "deletes": [{"key": {"id": 2}}],
            "updates": [{"key": {"id": 1}, "values": {"title": "alpha-2"}}],
            "inserts": [{"values": {"id": 3, "email": "c@example.com", "title": "gamma"}}],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["updated"] == 1
    assert body["inserted"] == 1
    assert body["deleted"] == 1
    assert _titles(client, conn_id) == [
        (1, "a@example.com", "alpha-2"),
        (3, "c@example.com", "gamma"),
    ]


def test_failed_batch_rolls_back(client: TestClient) -> None:
    conn_id = client.connection_id
    response = client.post(
        f"/api/connections/{conn_id}/changes",
        json={
            "table": "items",
            "inserts": [
                {"values": {"id": 4, "email": "d@example.com", "title": "delta"}},
                {"values": {"id": 5, "email": "a@example.com", "title": "duplicate"}},
            ],
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "constraint_violation"
    assert "уникальн" in response.json()["error"]["message"]
    assert _titles(client, conn_id) == [
        (1, "a@example.com", "alpha"),
        (2, "b@example.com", "beta"),
    ]


def test_missing_row_and_read_only(client: TestClient) -> None:
    missing = client.post(
        f"/api/connections/{client.connection_id}/changes",
        json={"table": "items", "updates": [{"key": {"id": 99}, "values": {"title": "nope"}}]},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "row_not_found"

    readonly = client.post(
        f"/api/connections/{client.readonly_id}/changes",
        json={"table": "items", "deletes": [{"key": {"id": 1}}]},
    )
    assert readonly.status_code == 403
    assert _titles(client, client.connection_id) == [
        (1, "a@example.com", "alpha"),
        (2, "b@example.com", "beta"),
    ]


def test_update_primary_key_column(client: TestClient) -> None:
    """Регрессия (редактирование колонок ID): колонка первичного ключа
    редактируется - строка ищется по исходному значению ключа, новое
    значение применяется как обычная колонка UPDATE."""
    conn_id = client.connection_id
    response = client.post(
        f"/api/connections/{conn_id}/changes",
        json={
            "table": "items",
            "updates": [
                {"key": {"id": 2}, "values": {"id": 20, "title": "beta-2"}},
            ],
        },
    )
    assert response.status_code == 200
    assert response.json()["updated"] == 1
    assert _titles(client, conn_id) == [
        (1, "a@example.com", "alpha"),
        (20, "b@example.com", "beta-2"),
    ]
