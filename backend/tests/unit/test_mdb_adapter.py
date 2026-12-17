"""Тесты чтения .mdb через mdbtools: список таблиц, схема, данные (P4.5)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.adapters.base import ConnectionConfig, ReadOnlyViolationError, UnsupportedDriverError
from app.db.adapters.mdb_adapter import MdbAdapter, parse_mdb_schema_ddl, parse_mdb_tables_output
from app.main import create_app

_SAMPLE_DDL = """
-- MDB Tools - A library for reading MS Access database files
CREATE TABLE [Customers]
 (
    [ID] INTEGER NOT NULL,
    [CompanyName] VARCHAR (80) NOT NULL,
    [Balance] CURRENCY,
    [IsActive] BOOLEAN,
    [CreatedAt] DATETIME,
    PRIMARY KEY ([ID])
);
CREATE TABLE [Orders]
 (
    [OrderID] INTEGER PRIMARY KEY,
    [CustomerID] INTEGER,
    [Total] DOUBLE
);
"""


def _mock_mdbtools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda tool: f"/usr/bin/{tool}")

    def _fake_run(args: list[str], **_kwargs: object) -> SimpleNamespace:
        cmd = args[0]
        if cmd == "mdb-tables":
            return SimpleNamespace(
                returncode=0, stdout="Customers\nOrders\nMSysObjects\n", stderr=""
            )
        if cmd == "mdb-schema":
            return SimpleNamespace(returncode=0, stdout=_SAMPLE_DDL, stderr="")
        if cmd == "mdb-export":
            tbl = args[-1]
            if tbl == "Customers":
                csv_out = (
                    "ID,CompanyName,Balance,IsActive,CreatedAt\n"
                    '1,"ООО Альфа",1250.50,1,2025-01-10 12:00:00\n'
                    '2,"ЗАО Бета",,0,2025-02-20 09:30:00\n'
                )
            else:
                csv_out = "OrderID,CustomerID,Total\n10,1,500.25\n11,2,99.9\n"
            return SimpleNamespace(returncode=0, stdout=csv_out, stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="unknown")

    monkeypatch.setattr(subprocess, "run", _fake_run)


def test_mdb_parsers_and_missing_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tables = parse_mdb_tables_output("Customers\nMSysACEs\nOrders\n")
    assert tables == ["Customers", "Orders"]

    schema = parse_mdb_schema_ddl(_SAMPLE_DDL)
    cust_cols, cust_idx = schema["customers"]
    assert [c.name for c in cust_cols] == ["ID", "CompanyName", "Balance", "IsActive", "CreatedAt"]
    assert cust_cols[0].primary_key is True
    assert cust_cols[1].data_type == "VARCHAR(80)"
    assert cust_cols[2].data_type == "NUMERIC"
    assert cust_idx[0].columns == ["ID"]

    mdb_file = tmp_path / "demo.mdb"
    mdb_file.write_bytes(b"Standard Jet DB")
    monkeypatch.setattr(shutil, "which", lambda _tool: None)

    # Этап 16: авто-режим без mdbtools переключается на чистый Python (access-parser),
    # поэтому для проверки ошибки явно требуем mdbtools
    adapter = MdbAdapter(
        ConnectionConfig(
            kind="mdb",
            file_path=str(mdb_file),
            params={"mdb_backend": "mdbtools"},
        )
    )
    with pytest.raises(UnsupportedDriverError):
        adapter.connect()


def test_mdb_adapter_and_api_read_via_mdbtools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    mdb_file = tmp_path / "corp.mdb"
    mdb_file.write_bytes(b"Standard Jet DB")
    _mock_mdbtools(monkeypatch)

    adapter = MdbAdapter(ConnectionConfig(kind="mdb", file_path=str(mdb_file), read_only=True))
    res = adapter.test_connection()
    assert res.ok is True
    assert "mdbtools" in (res.server_version or "")
    assert "таблиц: 2" in (res.server_version or "")
    with pytest.raises(ReadOnlyViolationError):
        adapter.execute("DELETE FROM Customers")
    adapter.close()

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={"name": "access-corp", "kind": "mdb", "params": {"file_path": str(mdb_file)}},
            ).json()["id"]

            tree = client.get(f"/api/connections/{conn_id}/tree").json()
            assert [t["name"] for t in tree["databases"][0]["tables"]] == ["Customers", "Orders"]

            rows_resp = client.post(
                f"/api/connections/{conn_id}/rows",
                json={"table": "Customers", "search": "Альфа"},
            )
            assert rows_resp.status_code == 200
            rows = rows_resp.json()["rows"]
            assert len(rows) == 1
            assert rows[0]["CompanyName"] == "ООО Альфа"
            assert rows[0]["Balance"] == 1250.5

            q_resp = client.post(
                f"/api/connections/{conn_id}/query",
                json={"sql": "SELECT SUM(Total) FROM Orders"},
            )
            assert q_resp.status_code == 200
            assert q_resp.json()["rows"][0][0] == pytest.approx(600.15)
    finally:
        get_settings.cache_clear()
