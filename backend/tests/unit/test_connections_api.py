"""Тесты REST API подключений, проверки соединения и дерева метаданных (P1.10)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def _prepare_sample_sqlite(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript("""
            CREATE TABLE departments (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL
            );
            CREATE TABLE employees (
                id INTEGER PRIMARY KEY,
                dept_id INTEGER REFERENCES departments (id),
                full_name TEXT NOT NULL
            );
            CREATE INDEX idx_emp_name ON employees (full_name);
            """)
        conn.commit()
    finally:
        conn.close()


def test_connections_crud_test_and_metadata_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    _prepare_sample_sqlite(target_db)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            # 1. Проверка параметров до сохранения
            test_resp = client.post(
                "/api/connections/test",
                json={"kind": "sqlite", "params": {"file_path": str(target_db)}},
            )
            assert test_resp.status_code == 200
            assert test_resp.json()["ok"] is True

            # 2. Создание подключения
            create_resp = client.post(
                "/api/connections",
                json={
                    "name": "local-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                    "password": "unused-secret-value",
                    "read_only": False,
                },
            )
            assert create_resp.status_code == 201
            created = create_resp.json()
            conn_id = created["id"]
            assert created["has_password"] is True
            assert "password" not in created

            # 3. Список и карточка
            list_resp = client.get("/api/connections")
            assert list_resp.status_code == 200
            assert len(list_resp.json()) == 1

            get_resp = client.get(f"/api/connections/{conn_id}")
            assert get_resp.status_code == 200
            assert get_resp.json()["name"] == "local-sqlite"

            # 4. Тест сохраненного подключения пишет статус и метрики
            saved_test = client.post(f"/api/connections/{conn_id}/test")
            assert saved_test.status_code == 200
            assert saved_test.json()["ok"] is True

            # 5. Дерево база -> таблицы -> колонки и индексы
            dbs_resp = client.get(f"/api/connections/{conn_id}/databases")
            assert dbs_resp.status_code == 200
            assert "main" in dbs_resp.json()

            tables_resp = client.get(
                f"/api/connections/{conn_id}/tables", params={"database": "main"}
            )
            assert tables_resp.status_code == 200
            table_names = [t["name"] for t in tables_resp.json()]
            assert table_names == ["departments", "employees"]

            cols_resp = client.get(f"/api/connections/{conn_id}/tables/employees/columns")
            assert cols_resp.status_code == 200
            cols_body = cols_resp.json()
            assert [c["name"] for c in cols_body["columns"]] == ["id", "dept_id", "full_name"]
            assert any(idx["name"] == "idx_emp_name" for idx in cols_body["indexes"])

            tree_resp = client.get(f"/api/connections/{conn_id}/tree")
            assert tree_resp.status_code == 200
            tree = tree_resp.json()
            assert tree["connection_id"] == conn_id
            assert tree["databases"][0]["database"] == "main"
            emp_node = next(t for t in tree["databases"][0]["tables"] if t["name"] == "employees")
            assert len(emp_node["columns"]) == 3

            # 6. Метрики доступа и история статусов заполнены
            metrics_resp = client.get(f"/api/connections/{conn_id}/metrics")
            assert metrics_resp.status_code == 200
            assert metrics_resp.json()["summary"]["count"] >= 5

            hist_resp = client.get(f"/api/connections/{conn_id}/status-history")
            assert hist_resp.status_code == 200
            assert hist_resp.json()[0]["status"] == "up"

            # 7. Обновление и удаление
            upd_resp = client.put(
                f"/api/connections/{conn_id}",
                json={"name": "local-sqlite-renamed", "read_only": True},
            )
            assert upd_resp.status_code == 200
            assert upd_resp.json()["name"] == "local-sqlite-renamed"
            assert upd_resp.json()["read_only"] is True

            del_resp = client.delete(f"/api/connections/{conn_id}")
            # Этап 17: DELETE теперь возвращает 200 с итогом удаления файла
            assert del_resp.status_code == 200
            del_body = del_resp.json()
            assert del_body["id"] == conn_id
            assert del_body["name"] == "local-sqlite-renamed"
            assert del_body["file_deleted"] is False  # sqlite-файл вне upload_dir
            assert client.get(f"/api/connections/{conn_id}").status_code == 404
    finally:
        get_settings.cache_clear()


def test_tree_survives_broken_table_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Задача 6.2: ошибка чтения колонок одной таблицы не роняет все дерево -
    «битая» таблица показывается без колонок, остальные - целиком."""
    from app.db.adapters import sqlite as sqlite_adapter

    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    _prepare_sample_sqlite(target_db)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    original_list_columns = sqlite_adapter.SQLiteAdapter.list_columns

    def broken_list_columns(self, table, database=None):
        if str(table).casefold() == "employees":
            from app.db.adapters.base import QueryExecutionError

            raise QueryExecutionError("Нет прав на колонки таблицы employees")
        return original_list_columns(self, table, database=database)

    try:
        app = create_app()
        with TestClient(app) as client:
            create_resp = client.post(
                "/api/connections",
                json={
                    "name": "local-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            )
            assert create_resp.status_code == 201, create_resp.text
            conn_id = create_resp.json()["id"]

            monkeypatch.setattr(sqlite_adapter.SQLiteAdapter, "list_columns", broken_list_columns)
            tree_resp = client.get(f"/api/connections/{conn_id}/tree")
            assert tree_resp.status_code == 200, tree_resp.text
            tree = tree_resp.json()
            tables = {item["name"]: item for item in tree["databases"][0]["tables"]}
            assert set(tables) == {"departments", "employees"}
            assert len(tables["departments"]["columns"]) == 2
            assert tables["employees"]["columns"] == []  # без колонок, но в дереве
    finally:
        monkeypatch.setattr(sqlite_adapter.SQLiteAdapter, "list_columns", original_list_columns)
        get_settings.cache_clear()
