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
        conn.executescript(
            """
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
            """
        )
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
