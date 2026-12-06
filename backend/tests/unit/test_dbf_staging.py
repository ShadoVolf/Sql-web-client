"""Тесты импорта .dbf в staging SQLite для быстрого просмотра (P4.3)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import dbf
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def _seed_large_dbf(folder: Path) -> None:
    tbl = dbf.Table(
        str(folder / "big_items.dbf"),
        "ID N(8,0); TITLE C(30); PRICE N(10,2); DT D",
        codepage="cp1251",
    )
    tbl.open(mode=dbf.READ_WRITE)
    for i in range(1, 1501):
        tbl.append((i, f"Товар #{i}", round(i * 1.5, 2), date(2025, 1, 1)))
    tbl.close()

    dict_tbl = dbf.Table(str(folder / "dict.dbf"), "CODE C(10); NAME C(25)", codepage="cp1251")
    dict_tbl.open(mode=dbf.READ_WRITE)
    dict_tbl.append(("A1", "Справочник 1"))
    dict_tbl.close()


def test_import_dbf_to_staging_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service_db = tmp_path / "service.db"
    staging_dir = tmp_path / "staging"
    dbf_dir = tmp_path / "dbf_src"
    dbf_dir.mkdir()
    _seed_large_dbf(dbf_dir)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("STAGING_DIR", str(staging_dir))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={
                    "name": "big-dbf",
                    "kind": "dbf",
                    "params": {"folder_path": str(dbf_dir), "encoding": "cp1251"},
                },
            ).json()["id"]

            imp = client.post(f"/api/files/dbf/{conn_id}/import-staging")
            assert imp.status_code == 200
            body = imp.json()
            assert body["total_rows"] == 1501
            assert Path(body["file_path"]).exists()
            assert Path(body["file_path"]).parent == staging_dir

            staging_id = body["staging_connection_id"]
            conns = client.get("/api/connections").json()
            stg = next(c for c in conns if c["id"] == staging_id)
            assert stg["kind"] == "sqlite"
            assert stg["params"]["staging"] is True
            assert stg["params"]["source_kind"] == "dbf"
            assert stg["params"]["source_connection_id"] == conn_id

            # Быстрое чтение и поиск по staging SQLite через стандартное API таблиц и SQL
            rows_resp = client.post(
                f"/api/connections/{staging_id}/rows",
                json={"table": "big_items", "page": 2, "page_size": 50, "search": "Товар #149"},
            )
            assert rows_resp.status_code == 200
            assert rows_resp.json()["total"] == 11  # #149 and #1490..#1499

            q_resp = client.post(
                f"/api/connections/{staging_id}/query",
                json={"sql": "SELECT COUNT(*) FROM big_items"},
            )
            assert q_resp.status_code == 200
            assert q_resp.json()["rows"] == [[1500]]
    finally:
        get_settings.cache_clear()
