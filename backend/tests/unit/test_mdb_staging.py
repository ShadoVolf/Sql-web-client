"""Тесты импорта .mdb в staging SQLite: структура, конвертация типов, просмотр в гриде (P4.6)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app

_DDL = """
CREATE TABLE [Clients] (
    [ID] COUNTER PRIMARY KEY,
    [Name] VARCHAR (60) NOT NULL,
    [CreditLimit] CURRENCY,
    [Vip] BOOLEAN,
    [Joined] DATETIME
);
"""


def _mock_mdbtools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda tool: f"/usr/bin/{tool}")

    def _fake_run(args: list[str], **_kwargs: object) -> SimpleNamespace:
        cmd = args[0]
        if cmd == "mdb-tables":
            return SimpleNamespace(returncode=0, stdout="Clients\n", stderr="")
        if cmd == "mdb-schema":
            return SimpleNamespace(returncode=0, stdout=_DDL, stderr="")
        if cmd == "mdb-export":
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "ID,Name,CreditLimit,Vip,Joined\n"
                    '1,"ООО Вектор",50000.75,1,2025-02-01 10:15:00\n'
                    '2,"ИП Смирнов",1200.00,0,2025-02-02 11:00:00\n'
                ),
                stderr="",
            )
        return SimpleNamespace(returncode=1, stdout="", stderr="unknown")

    monkeypatch.setattr(subprocess, "run", _fake_run)


def test_import_mdb_to_staging_sqlite_and_view_in_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    staging_dir = tmp_path / "staging"
    mdb_file = tmp_path / "crm.mdb"
    mdb_file.write_bytes(b"Standard Jet DB")
    _mock_mdbtools(monkeypatch)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("STAGING_DIR", str(staging_dir))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={"name": "crm-access", "kind": "mdb", "params": {"file_path": str(mdb_file)}},
            ).json()["id"]

            imp = client.post(f"/api/files/mdb/{conn_id}/import-staging")
            assert imp.status_code == 200
            body = imp.json()
            assert body["total_rows"] == 2
            assert body["tables"] == [{"table": "Clients", "rows": 2}]
            staging_id = body["staging_connection_id"]

            # Проверяем сконвертированные типы и PK в staging SQLite
            struct = client.get(
                f"/api/connections/{staging_id}/structure",
                params={"table": "Clients"},
            ).json()
            type_map = {c["name"]: c["data_type"] for c in struct["columns"]}
            assert type_map["ID"] == "INTEGER"
            assert type_map["Name"] == "TEXT"
            assert type_map["CreditLimit"] == "REAL"
            assert type_map["Vip"] == "INTEGER"
            assert type_map["Joined"] == "TEXT"
            assert struct["primary_key"] == ["ID"]

            # Просмотр через общий API грида (/rows)
            grid = client.post(
                f"/api/connections/{staging_id}/rows",
                json={
                    "table": "Clients",
                    "page": 1,
                    "page_size": 50,
                    "sort": [{"column": "CreditLimit", "direction": "desc"}],
                },
            )
            assert grid.status_code == 200
            rows = grid.json()["rows"]
            assert [r["Name"] for r in rows] == ["ООО Вектор", "ИП Смирнов"]
            assert rows[0]["CreditLimit"] == pytest.approx(50000.75)
    finally:
        get_settings.cache_clear()
