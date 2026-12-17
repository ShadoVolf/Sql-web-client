"""Тесты загрузки .mdb на сервер: лимит размера и контроль свободного места (P4.4)."""

from __future__ import annotations

import shutil
from collections import namedtuple
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app

_DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


def test_mdb_upload_success_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service_db = tmp_path / "service.db"
    upload_dir = tmp_path / "uploads"

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("UPLOAD_DIR", str(upload_dir))
    monkeypatch.setenv("MDB_MAX_UPLOAD_MB", "1")
    monkeypatch.setenv("MDB_MIN_FREE_SPACE_MB", "1")
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            limits = client.get("/api/files/mdb/limits")
            assert limits.status_code == 200
            assert limits.json()["max_upload_mb"] == 1
            assert limits.json()["min_free_space_mb"] == 1

            # Неверное расширение отклоняется
            bad_ext = client.post(
                "/api/files/mdb/upload",
                files={"file": ("notes.txt", b"not-an-mdb", "text/plain")},
            )
            assert bad_ext.status_code == 400
            assert bad_ext.json()["error"]["code"] == "invalid_file_extension"

            # Успешная загрузка .mdb
            ok_resp = client.post(
                "/api/files/mdb/upload",
                files={
                    "file": (
                        "sales.mdb",
                        b"Standard Jet DB" + b"\x00" * 512,
                        "application/octet-stream",
                    )
                },
                data={"name": "Access Sales", "read_only": "true"},
            )
            assert ok_resp.status_code == 200
            body = ok_resp.json()
            assert body["connection_name"] == "Access Sales"
            saved_path = Path(body["file_path"])
            assert saved_path.exists()
            assert saved_path.parent == upload_dir

            # Превышение лимита размера (1 МБ) отклоняется, временный файл не остается
            too_big = b"X" * (1024 * 1024 + 128)
            big_resp = client.post(
                "/api/files/mdb/upload",
                files={"file": ("huge.mdb", too_big, "application/octet-stream")},
            )
            assert big_resp.status_code == 413
            assert big_resp.json()["error"]["code"] == "file_too_large"
            assert len(list(upload_dir.iterdir())) == 1  # остался только sales_*.mdb
    finally:
        get_settings.cache_clear()


def test_mdb_upload_checks_free_disk_space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service_db = tmp_path / "service.db"
    upload_dir = tmp_path / "uploads"

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("UPLOAD_DIR", str(upload_dir))
    monkeypatch.setenv("MDB_MAX_UPLOAD_MB", "10")
    monkeypatch.setenv("MDB_MIN_FREE_SPACE_MB", "500")
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: _DiskUsage(total=10**9, used=9 * 10**8, free=100 * 1024 * 1024),
    )

    try:
        app = create_app()
        with TestClient(app) as client:
            resp = client.post(
                "/api/files/mdb/upload",
                files={"file": ("small.mdb", b"Standard Jet DB", "application/octet-stream")},
            )
            assert resp.status_code == 507
            assert resp.json()["error"]["code"] == "insufficient_disk_space"
            assert list(upload_dir.iterdir()) == []
    finally:
        get_settings.cache_clear()


def test_mdb_upload_auto_name_index_and_manual_delete_removes_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Этап 17: имя подключения - автоматически по имени файла с числовым
    индексом при дубликате; ручное удаление подключения удаляет загруженный
    файл из upload_dir (а не только плановая очистка по расписанию)."""
    service_db = tmp_path / "service.db"
    upload_dir = tmp_path / "uploads"

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("UPLOAD_DIR", str(upload_dir))
    monkeypatch.setenv("MDB_MAX_UPLOAD_MB", "10")
    monkeypatch.setenv("MDB_MIN_FREE_SPACE_MB", "0")
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    payload = b"Standard Jet DB" + b"\x00" * 512
    try:
        app = create_app()
        with TestClient(app) as client:
            # 1. Без имени в форме: имя подключения берется из имени файла
            first = client.post(
                "/api/files/mdb/upload",
                files={"file": ("sales.mdb", payload, "application/octet-stream")},
            )
            assert first.status_code == 200
            assert first.json()["connection_name"] == "sales"
            saved_first = Path(first.json()["file_path"])
            assert saved_first.exists()

            # 2. Повторная загрузка того же файла: числовой индекс
            second = client.post(
                "/api/files/mdb/upload",
                files={"file": ("sales.mdb", payload, "application/octet-stream")},
            )
            assert second.status_code == 200
            assert second.json()["connection_name"] == "sales (2)"
            saved_second = Path(second.json()["file_path"])
            assert saved_second.exists()

            # 3. Ручное удаление подключения удаляет и файл на диске
            del_resp = client.delete(f"/api/connections/{first.json()['connection_id']}")
            assert del_resp.status_code == 200
            body = del_resp.json()
            assert body["id"] == first.json()["connection_id"]
            assert body["name"] == "sales"
            assert body["file_deleted"] is True
            assert body["file_path"] == first.json()["file_path"]
            assert body["freed_bytes"] == len(payload)
            assert not saved_first.exists()
            assert saved_second.exists()  # чужой файл не тронут

            # 4. Второе подключение удаляется вместе со своим файлом; каталог пуст
            del_second = client.delete(f"/api/connections/{second.json()['connection_id']}")
            assert del_second.status_code == 200
            assert del_second.json()["file_deleted"] is True
            assert list(upload_dir.iterdir()) == []
    finally:
        get_settings.cache_clear()
