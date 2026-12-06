"""Тесты чтения и записи .dbf через библиотеку dbf и API таблиц (P4.2)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import dbf
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.adapters.base import ConnectionConfig, ReadOnlyViolationError
from app.db.adapters.dbf_adapter import DbfAdapter
from app.main import create_app


def _seed_dbf(path: Path, codepage: str = "cp1251") -> None:
    tbl = dbf.Table(
        str(path), "ID N(8,0); NAME C(30); AMOUNT N(10,2); ACTIVE L; DT D", codepage=codepage
    )
    tbl.open(mode=dbf.READ_WRITE)
    tbl.append((1, "Иван", 100.5, True, date(2025, 2, 1)))
    tbl.append((2, "Ольга", 250.0, False, date(2025, 2, 2)))
    tbl.close()


def test_dbf_adapter_direct_read_write_and_rollback(tmp_path: Path) -> None:
    dbf_dir = tmp_path / "dbf"
    dbf_dir.mkdir()
    dbf_file = dbf_dir / "people.dbf"
    _seed_dbf(dbf_file, codepage="cp1251")

    adapter = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=str(dbf_dir),
            params={"folder_path": str(dbf_dir), "encoding": "cp1251"},
        )
    )
    adapter.connect()
    try:
        res = adapter.read_records("people")
        assert res.columns == ["ID", "NAME", "AMOUNT", "ACTIVE", "DT"]
        assert res.row_count == 2
        assert res.rows[0] == [1, "Иван", 100.5, 1, "2025-02-01"]

        # Прямая вставка через insert_record
        adapter.insert_record(
            "people",
            {"ID": 3, "NAME": "Сергей", "AMOUNT": 333.25, "ACTIVE": True, "DT": "2025-03-01"},
        )
        assert adapter.read_records("people").row_count == 3

        # Проверка отката транзакции
        adapter.begin()
        adapter.execute('UPDATE "people" SET "NAME" = ? WHERE "ID" = ?', ["Временный", 1])
        adapter.rollback()
        check = adapter.select('SELECT "NAME" FROM "people" WHERE "ID" = ?', [1])
        assert check.rows == [["Иван"]]
    finally:
        adapter.close()

    # Read-only запрещает запись
    ro = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=str(dbf_dir),
            params={"folder_path": str(dbf_dir), "encoding": "cp1251"},
            read_only=True,
        )
    )
    ro.connect()
    try:
        with pytest.raises(ReadOnlyViolationError):
            ro.insert_record("people", {"ID": 9, "NAME": "X"})
    finally:
        ro.close()


def test_dbf_tables_api_read_update_insert_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    dbf_dir = tmp_path / "dbf_api"
    dbf_dir.mkdir()
    _seed_dbf(dbf_dir / "clients.dbf", codepage="cp866")

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={
                    "name": "dbf-rw",
                    "kind": "dbf",
                    "params": {"folder_path": str(dbf_dir), "encoding": "cp866"},
                },
            ).json()["id"]

            # Чтение таблицы и структура
            read_resp = client.post(
                f"/api/connections/{conn_id}/rows",
                json={"table": "clients", "page": 1, "page_size": 10},
            )
            assert read_resp.status_code == 200
            rows = read_resp.json()["rows"]
            assert len(rows) == 2
            assert rows[0]["NAME"] == "Иван"

            struct = client.get(
                f"/api/connections/{conn_id}/structure", params={"table": "clients"}
            )
            assert struct.status_code == 200
            assert "CREATE TABLE" in struct.json()["ddl"]

            # Пакетное изменение: update + insert + delete
            changes = client.post(
                f"/api/connections/{conn_id}/changes",
                json={
                    "table": "clients",
                    "updates": [
                        {
                            "key": {"ID": 1, "NAME": "Иван"},
                            "values": {"NAME": "Иван Петров", "AMOUNT": 150.75},
                        }
                    ],
                    "inserts": [
                        {
                            "values": {
                                "ID": 3,
                                "NAME": "Анна",
                                "AMOUNT": 500.0,
                                "ACTIVE": True,
                                "DT": "2025-04-01",
                            }
                        }
                    ],
                    "deletes": [{"key": {"ID": 2, "NAME": "Ольга"}}],
                },
            )
            assert changes.status_code == 200
            assert changes.json()["updated"] == 1
            assert changes.json()["inserted"] == 1
            assert changes.json()["deleted"] == 1

            # Проверяем, что изменения реально записаны в .dbf файл на диске
            tbl = dbf.Table(str(dbf_dir / "clients.dbf"), codepage="cp866")
            tbl.open(mode=dbf.READ_ONLY)
            try:
                disk_rows = [(rec["ID"], rec["NAME"].rstrip(), rec["AMOUNT"]) for rec in tbl]
                assert disk_rows == [(1, "Иван Петров", 150.75), (3, "Анна", 500.0)]
            finally:
                tbl.close()
    finally:
        get_settings.cache_clear()
