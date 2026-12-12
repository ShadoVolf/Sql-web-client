"""Тесты экспорта текущей выборки таблицы в CSV (P2.9)."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.audit import list_operation_log


def _prepare_target_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                price REAL
            );
            INSERT INTO products (id, name, price) VALUES
                (1, 'Яблоко, сорт "Антоновка"', 120.5),
                (2, 'Груша', 150.0),
                (3, 'Яблоко красное', 140.0);
            """)
        conn.commit()
    finally:
        conn.close()


def test_export_filtered_sorted_csv_and_logs_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    _prepare_target_db(target_db)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            created = client.post(
                "/api/connections",
                json={
                    "name": "export-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            )
            conn_id = created.json()["id"]

            resp = client.post(
                f"/api/connections/{conn_id}/export/csv",
                headers={"X-User": "exporter"},
                json={
                    "database": "main",
                    "table": "products",
                    "search": "Яблоко",
                    "sort": [{"column": "id", "direction": "desc"}],
                },
            )
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/csv")
            assert 'filename="products.csv"' in resp.headers["content-disposition"]
            assert resp.content.startswith(b"\xef\xbb\xbf")

            text = resp.content.decode("utf-8-sig")
            lines = text.strip().splitlines()
            assert lines[0] == "id,name,price"
            assert len(lines) == 3
            assert lines[1].startswith("3,Яблоко красное,")
            assert '"Яблоко, сорт ""Антоновка"""' in lines[2]

            ops = list_operation_log(
                connection_id=conn_id,
                action="table_export_csv",
                db_path=service_db,
            )
            assert len(ops) == 1
            assert ops[0]["user"] == "exporter"
            assert ops[0]["rows_affected"] == 2
    finally:
        get_settings.cache_clear()


def test_export_filtered_sorted_xlsx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Экспорт текущей выборки таблицы в Excel .xlsx (Этап 25)."""
    import io

    from openpyxl import load_workbook

    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    _prepare_target_db(target_db)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            created = client.post(
                "/api/connections",
                json={
                    "name": "export-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            )
            conn_id = created.json()["id"]

            resp = client.post(
                f"/api/connections/{conn_id}/export/xlsx",
                headers={"X-User": "exporter"},
                json={
                    "database": "main",
                    "table": "products",
                    "search": "Яблоко",
                    "sort": [{"column": "id", "direction": "desc"}],
                },
            )
            assert resp.status_code == 200, resp.text
            assert resp.headers["content-type"].startswith(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
            assert 'filename="products.xlsx"' in resp.headers["content-disposition"]

            # та же отфильтрованная и отсортированная выборка, что и в CSV
            wb = load_workbook(io.BytesIO(resp.content))
            ws = wb.active
            assert ws.title == "products"
            rows = [list(row) for row in ws.iter_rows(values_only=True)]
            assert rows[0] == ["id", "name", "price"]
            assert len(rows) == 3
            assert rows[1][0] == 3
            assert rows[1][1] == "Яблоко красное"
            assert rows[2][1] == 'Яблоко, сорт "Антоновка"'

            ops = list_operation_log(
                connection_id=conn_id,
                action="table_export_xlsx",
                db_path=service_db,
            )
            assert len(ops) == 1
            assert ops[0]["rows_affected"] == 2
    finally:
        get_settings.cache_clear()
