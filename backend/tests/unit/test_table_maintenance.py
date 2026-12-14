"""Тесты очистки (TRUNCATE) и удаления (DROP) таблиц - дополнение к дизайнеру."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.adapters.base import QueryResult, TableInfo
from app.main import create_app
from app.services.table_maintenance import (
    build_drop_sql,
    build_truncate_sql,
    drop_table,
    plan_drop_table,
    plan_truncate_table,
    truncate_table,
)


def _prepare(path: Path) -> None:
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
            """
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "maintenance.db"
    _prepare(target)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/connections",
            json={"name": "maintenance", "kind": "sqlite", "params": {"file_path": str(target)}},
        )
        assert created.status_code == 201
        test_client.connection_id = created.json()["id"]
        created_ro = test_client.post(
            "/api/connections",
            json={
                "name": "maintenance-ro",
                "kind": "sqlite",
                "params": {"file_path": str(target)},
                "read_only": True,
            },
        )
        assert created_ro.status_code == 201
        test_client.read_only_id = created_ro.json()["id"]
        yield test_client
    get_settings.cache_clear()


def _rows(client: TestClient, table: str = "people"):
    response = client.post(
        f"/api/connections/{client.connection_id}/rows",
        json={"table": table, "database": "main", "page": 1, "page_size": 50},
    )
    assert response.status_code == 200
    return response.json()


def _structure(client: TestClient, table: str):
    return client.get(
        f"/api/connections/{client.connection_id}/structure",
        params={"table": table, "database": "main"},
    )


def test_truncate_table_deletes_rows_keeps_structure(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/truncate-table",
        json={"table": "people", "database": "main"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["table"] == "people"
    assert body["deleted_rows"] == 2
    assert body["dry_run"] is False
    assert len(body["statements"]) == 1
    # SQLite TRUNCATE не имеет - используется DELETE FROM
    assert "DELETE FROM" in body["statements"][0]
    assert body["used_truncate"] is False

    rows = _rows(client)
    assert rows["total"] == 0

    structure = _structure(client, "people")
    assert structure.status_code == 200
    names = [column["name"] for column in structure.json()["columns"]]
    assert names == ["id", "email", "name"]  # структура не тронута


def test_truncate_table_dry_run_returns_statement_without_changes(
    client: TestClient,
) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/truncate-table",
        json={"table": "people", "database": "main", "dry_run": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is True
    assert body["deleted_rows"] == 2  # число строк сообщается заранее
    assert "DELETE FROM" in body["statements"][0]

    assert _rows(client)["total"] == 2  # ничего не выполнено


def test_truncate_table_use_delete_forces_delete_statement(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/truncate-table",
        json={"table": "people", "database": "main", "use_delete": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["used_truncate"] is False
    assert "DELETE FROM" in body["statements"][0]
    assert _rows(client)["total"] == 0


def test_drop_table_removes_table(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/drop-table",
        json={"table": "people", "database": "main"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["table"] == "people"
    assert body["dry_run"] is False
    assert len(body["statements"]) == 1
    assert "DROP TABLE" in body["statements"][0]

    structure = _structure(client, "people")
    assert structure.status_code == 404

    listed = client.get(f"/api/connections/{client.connection_id}/tables")
    assert listed.status_code == 200
    assert all(item["name"] != "people" for item in listed.json())


def test_drop_table_dry_run_keeps_table(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/drop-table",
        json={"table": "people", "database": "main", "dry_run": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is True
    assert "DROP TABLE" in body["statements"][0]
    assert _structure(client, "people").status_code == 200  # таблица на месте


def test_truncate_unknown_table(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/truncate-table",
        json={"table": "missing", "database": "main"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "table_not_found"


def test_drop_unknown_table(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.connection_id}/drop-table",
        json={"table": "missing", "database": "main"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "table_not_found"


def test_truncate_rejects_read_only_connection(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.read_only_id}/truncate-table",
        json={"table": "people", "database": "main"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "read_only_violation"


def test_drop_rejects_read_only_connection(client: TestClient) -> None:
    response = client.post(
        f"/api/connections/{client.read_only_id}/drop-table",
        json={"table": "people", "database": "main"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "read_only_violation"


def test_truncate_after_refill_counts_fresh_rows(client: TestClient) -> None:
    first = client.post(
        f"/api/connections/{client.connection_id}/truncate-table",
        json={"table": "people", "database": "main"},
    )
    assert first.status_code == 200

    inserted = client.post(
        f"/api/connections/{client.connection_id}/changes",
        json={
            "table": "people",
            "database": "main",
            "updates": [],
            "deletes": [],
            "inserts": [{"values": {"id": 5, "email": "x@y.z", "name": "Cid"}}],
        },
    )
    assert inserted.status_code == 200

    second = client.post(
        f"/api/connections/{client.connection_id}/truncate-table",
        json={"table": "people", "database": "main"},
    )
    assert second.status_code == 200
    assert second.json()["deleted_rows"] == 1


class _FakeMaintenanceAdapter:
    """Минимальный адаптер для проверки сборки операторов по диалектам."""

    def __init__(self, kind: str, read_only: bool = False) -> None:
        from app.db.adapters.base import ConnectionConfig

        self.kind = kind
        self.config = ConnectionConfig(kind=kind, read_only=read_only)
        self.executed: list[str] = []

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        return [TableInfo(name="people", schema=None, table_type="table")]

    def select(self, sql: str, *args, **kwargs) -> QueryResult:
        return QueryResult(columns=["total"], rows=[[7]], row_count=1, duration_ms=0)

    def begin(self) -> None:
        pass

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def execute(self, sql: str, *args, **kwargs):
        self.executed.append(sql)
        from app.db.adapters.base import ExecuteResult

        return ExecuteResult(row_count=0, duration_ms=0)


def test_truncate_sql_by_dialect() -> None:
    # нативный TRUNCATE на MySQL и MSSQL
    assert build_truncate_sql("mysql", "`db`.`people`") == "TRUNCATE TABLE `db`.`people`;"
    assert build_truncate_sql("mssql", "[db].[dbo].[people]") == (
        "TRUNCATE TABLE [db].[dbo].[people];"
    )
    # остальные диалекты и принудительный use_delete - DELETE FROM
    assert build_truncate_sql("sqlite", '"people"') == 'DELETE FROM "people";'
    assert build_truncate_sql("mysql", "`db`.`people`", use_delete=True) == (
        "DELETE FROM `db`.`people`;"
    )
    assert build_truncate_sql("mdb", "[people]") == "DELETE FROM [people];"


def test_drop_sql_form() -> None:
    assert build_drop_sql("`db`.`people`") == "DROP TABLE `db`.`people`;"
    assert build_drop_sql("[db].[dbo].[people]") == "DROP TABLE [db].[dbo].[people];"


def test_plan_truncate_native_for_mysql() -> None:
    adapter = _FakeMaintenanceAdapter("mysql")
    canonical, statements, deleted_rows, used_truncate = plan_truncate_table(
        adapter, kind="mysql", table="people", database="appdb"
    )
    assert canonical == "people"
    assert statements == ["TRUNCATE TABLE `appdb`.`people`;"]
    assert deleted_rows == 7
    assert used_truncate is True


def test_plan_drop_rejects_dbf_mirror() -> None:
    adapter = _FakeMaintenanceAdapter("dbf")
    with pytest.raises(Exception) as exc_info:
        plan_drop_table(adapter, kind="dbf", table="people")
    assert getattr(exc_info.value, "code", "") == "drop_not_supported"


def test_drop_and_truncate_execute_on_fake_adapter() -> None:
    adapter = _FakeMaintenanceAdapter("sqlite")
    truncate_result = truncate_table(adapter, kind="sqlite", table="people")
    assert truncate_result.deleted_rows == 7
    # без явной базы qualify_table для sqlite добавляет схему main
    assert adapter.executed == ['DELETE FROM "main"."people";']

    drop_result = drop_table(adapter, kind="sqlite", table="people")
    assert drop_result.statements == ['DROP TABLE "main"."people";']
    assert adapter.executed[-1] == 'DROP TABLE "main"."people";'


def test_read_only_service_rejects_before_statements() -> None:
    adapter = _FakeMaintenanceAdapter("sqlite", read_only=True)
    with pytest.raises(Exception) as truncate_error:
        truncate_table(adapter, kind="sqlite", table="people")
    with pytest.raises(Exception) as drop_error:
        drop_table(adapter, kind="sqlite", table="people")
    assert getattr(truncate_error.value, "code", "") == "read_only_violation"
    assert getattr(drop_error.value, "code", "") == "read_only_violation"
    assert adapter.executed == []  # ни один оператор не выполнен
