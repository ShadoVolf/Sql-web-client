"""Тесты хранения staging-подключений в connections и их очистки по кнопке/расписанию (P4.8)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import dbf
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.service_db import service_db_session
from app.main import create_app
from app.services.staging import StagingCleanupScheduler


def _make_dbf_folder(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    tbl = dbf.Table(str(folder / "items.dbf"), "ID N(6,0); NAME C(20)", codepage="cp866")
    tbl.open(mode=dbf.READ_WRITE)
    tbl.append((1, "Элемент"))
    tbl.close()


def test_staging_stored_in_connections_and_cleaned_by_button_and_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    staging_dir = tmp_path / "staging"
    dbf_dir = tmp_path / "dbf_dir"
    _make_dbf_folder(dbf_dir)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("STAGING_DIR", str(staging_dir))
    monkeypatch.setenv("STAGING_TTL_HOURS", "24")
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            src_id = client.post(
                "/api/connections",
                json={
                    "name": "dbf-source",
                    "kind": "dbf",
                    "params": {"folder_path": str(dbf_dir), "encoding": "cp866"},
                },
            ).json()["id"]

            imp_old = client.post(
                f"/api/files/dbf/{src_id}/import-staging",
                json={"name": "Old Staging"},
            ).json()
            imp_new = client.post(
                f"/api/files/dbf/{src_id}/import-staging",
                json={"name": "Fresh Staging"},
            ).json()

            old_id = imp_old["staging_connection_id"]
            new_id = imp_new["staging_connection_id"]
            old_file = Path(imp_old["file_path"])
            new_file = Path(imp_new["file_path"])
            assert old_file.exists() and new_file.exists()

            # Состариваем Old Staging на 48 часов в params.created_at
            old_ts = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
            with service_db_session(service_db) as conn:
                row = conn.execute(
                    "SELECT params FROM connections WHERE id = ?", (old_id,)
                ).fetchone()
                params = json.loads(row["params"])
                params["created_at"] = old_ts
                conn.execute(
                    "UPDATE connections SET params = ? WHERE id = ?",
                    (json.dumps(params), old_id),
                )

            listing = client.get("/api/files/staging").json()
            assert {item["id"] for item in listing["items"]} == {old_id, new_id}

            # Попытка очистить не-staging подключение отклоняется
            non_stg = client.post("/api/files/staging/cleanup", json={"connection_id": src_id})
            assert non_stg.status_code == 400
            assert non_stg.json()["error"]["code"] == "not_staging_connection"

            # Плановая очистка по TTL=24 ч удаляет только Old Staging и его файл
            scheduler = StagingCleanupScheduler(ttl_hours=24, pool_manager=app.state.pool_manager)
            sched_res = asyncio.run(scheduler.run_once())
            assert sched_res["deleted_count"] == 1
            assert sched_res["deleted_connections"][0]["id"] == old_id
            assert not old_file.exists()
            assert new_file.exists()

            # Ручная очистка по кнопке удаляет оставшийся Fresh Staging из connections и с диска
            btn_res = client.post("/api/files/staging/cleanup", json={"expired_only": False})
            assert btn_res.status_code == 200
            btn_body = btn_res.json()
            assert btn_body["deleted_count"] == 1
            assert btn_body["deleted_connections"][0]["id"] == new_id
            assert btn_body["remaining_count"] == 0
            assert not new_file.exists()

            # Исходное DBF-подключение в connections не затронуто
            conns = client.get("/api/connections").json()
            assert [c["id"] for c in conns] == [src_id]
    finally:
        get_settings.cache_clear()
