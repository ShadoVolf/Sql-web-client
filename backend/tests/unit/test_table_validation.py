"""Тесты проверки типов колонок и текста ошибок ограничений (P2.3)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.adapters.base import QueryExecutionError
from app.main import create_app
from app.services.values import humanize_query_error


def _prepare(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE dept (id INTEGER PRIMARY KEY);
            INSERT INTO dept (id) VALUES (1);
            CREATE TABLE people (
                id INTEGER PRIMARY KEY,
                age INTEGER CHECK (age >= 0),
                code VARCHAR(3),
                born DATE,
                note TEXT NOT NULL,
                dept_id INTEGER REFERENCES dept (id)
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "typed.db"
    _prepare(target)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/connections",
            json={"name": "typed", "kind": "sqlite", "params": {"file_path": str(target)}},
        )
        assert created.status_code == 201
        test_client.connection_id = created.json()["id"]
        yield test_client
    get_settings.cache_clear()


def _insert(client: TestClient, values: dict) -> object:
    return client.post(
        f"/api/connections/{client.connection_id}/changes",
        json={"table": "people", "inserts": [{"values": values}]},
    )


def test_rejects_wrong_type_length_and_null(client: TestClient) -> None:
    bad_type = _insert(client, {"id": 1, "age": "нет", "note": "ok"})
    assert bad_type.status_code == 400
    assert bad_type.json()["error"]["code"] == "value_validation"
    assert "age" in bad_type.json()["error"]["message"]

    too_long = _insert(client, {"id": 1, "age": "10", "code": "abcd", "note": "ok"})
    assert too_long.status_code == 400
    assert "3" in too_long.json()["error"]["message"]

    empty = _insert(client, {"id": 1, "note": None, "age": 1})
    assert empty.status_code == 400
    assert "note" in empty.json()["error"]["message"]
    assert "пустое" in empty.json()["error"]["message"]

    rows = client.post(
        f"/api/connections/{client.connection_id}/rows",
        json={"table": "people"},
    )
    assert rows.json()["total"] == 0


def test_coerces_valid_values(client: TestClient) -> None:
    response = _insert(
        client,
        {"id": 1, "age": "8", "code": "ab", "born": "2024-05-01", "note": "ok", "dept_id": "1"},
    )
    assert response.status_code == 200
    rows = client.post(
        f"/api/connections/{client.connection_id}/rows",
        json={"table": "people"},
    )
    row = rows.json()["rows"][0]
    assert row["age"] == 8
    assert row["born"] == "2024-05-01"
    assert row["dept_id"] == 1


def test_constraint_errors_are_readable_and_atomic(client: TestClient) -> None:
    check = _insert(client, {"id": 1, "age": -1, "note": "ok"})
    assert check.status_code == 400
    assert check.json()["error"]["code"] == "constraint_violation"
    assert "проверочн" in check.json()["error"]["message"]

    foreign = _insert(client, {"id": 2, "dept_id": 9, "note": "ok"})
    assert foreign.status_code == 409
    assert "внешнего ключа" in foreign.json()["error"]["message"]

    rows = client.post(
        f"/api/connections/{client.connection_id}/rows",
        json={"table": "people"},
    )
    assert rows.json()["total"] == 0


def test_humanize_messages_for_other_engines() -> None:
    unique = humanize_query_error(
        QueryExecutionError("Duplicate entry 'a@x' for key 'people.email'")
    )
    assert unique.http_status == 409
    assert "уникальн" in unique.message
    assert "email" in unique.message

    mssql = humanize_query_error(
        QueryExecutionError(
            "Violation of UNIQUE KEY constraint 'UQ_email'. Cannot insert duplicate key"
        )
    )
    assert mssql.code == "constraint_violation"

    db2 = humanize_query_error(QueryExecutionError("SQL0803N A unique index was violated"))
    assert "уникальн" in db2.message

    fk = humanize_query_error(QueryExecutionError("SQL0530N foreign key constraint failed"))
    assert "внешнего ключа" in fk.message
