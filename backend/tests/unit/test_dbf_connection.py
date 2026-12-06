"""Тесты подключения типа DBF: папка, таблицы-файлы и выбор кодировки (P4.1)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import dbf
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def _make_dbf(path: Path, schema: str, rows: list[tuple], *, codepage: str) -> None:
    table = dbf.Table(str(path), schema, codepage=codepage)
    table.open(mode=dbf.READ_WRITE)
    for row in rows:
        table.append(row)
    table.close()


def test_dbf_folder_connection_encodings_and_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    dbf_dir = tmp_path / "dbf_folder"
    dbf_dir.mkdir()

    _make_dbf(
        dbf_dir / "clients.dbf",
        "id N(8,0); name C(30); created D",
        [(1, "ООО Ромашка", date(2025, 1, 15))],
        codepage="cp866",
    )
    _make_dbf(
        dbf_dir / "orders.dbf",
        "ord_id N(8,0); amount N(10,2); paid L",
        [(10, 99.5, True)],
        codepage="cp866",
    )

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            # Проверка несохраненного подключения DBF
            test_resp = client.post(
                "/api/connections/test",
                json={"kind": "dbf", "params": {"folder_path": str(dbf_dir), "encoding": "cp866"}},
            )
            assert test_resp.status_code == 200
            assert test_resp.json()["ok"] is True
            assert "cp866" in test_resp.json()["server_version"]
            assert "файлов: 2" in test_resp.json()["server_version"]

            # Неподдерживаемая кодировка отклоняется
            bad_enc = client.post(
                "/api/connections",
                json={
                    "name": "bad-dbf",
                    "kind": "dbf",
                    "params": {"folder_path": str(dbf_dir), "encoding": "latin99"},
                },
            )
            assert bad_enc.status_code == 400
            assert bad_enc.json()["error"]["code"] == "invalid_dbf_encoding"

            # Инспекция папки перед созданием (P4.1)
            insp = client.get(
                "/api/files/dbf/inspect",
                params={"folder_path": str(dbf_dir), "encoding": "cp1251"},
            )
            assert insp.status_code == 200
            insp_data = insp.json()
            assert insp_data["encoding"] == "cp1251"
            assert [t["name"] for t in insp_data["tables"]] == ["clients", "orders"]

            # Создание подключения и дерево объектов
            created = client.post(
                "/api/connections",
                json={
                    "name": "dbf-dos",
                    "kind": "dbf",
                    "params": {"folder_path": str(dbf_dir), "encoding": "cp866"},
                },
            )
            assert created.status_code == 201
            conn_id = created.json()["id"]

            dbs = client.get(f"/api/connections/{conn_id}/databases").json()
            assert dbs == ["dbf"]

            tables = client.get(f"/api/connections/{conn_id}/tables").json()
            assert [t["name"] for t in tables] == ["clients", "orders"]

            tree = client.get(f"/api/connections/{conn_id}/tree").json()
            assert len(tree["databases"]) == 1
            col_names = [c["name"] for c in tree["databases"][0]["tables"][0]["columns"]]
            assert col_names == ["ID", "NAME", "CREATED"]
    finally:
        get_settings.cache_clear()
