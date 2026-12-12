"""Интеграционные тесты файловых источников .dbf и .mdb (P9.2).

.dbf проверяется на реальных файлах через службу подключений, импорт в
staging и синхронизацию в SQLite (кодировки cp866 и cp1251) - как и Docker-
варианты, этот тест идет в общем прогоне. .mdb требует mdbtools (Linux)
или pyodbc + Access Database Engine (Windows): если инструментария нет,
тест пропускается с понятной причиной.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.db.adapters.base import ConnectionConfig
from app.db.adapters.dbf_adapter import DbfAdapter
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.pool import ConnectionPoolManager
from app.services.staging import import_dbf_to_staging
from app.services.sync_engine import run_sync
from app.services.sync_tasks import create_sync_task

pytestmark = [pytest.mark.integration]


def _seed_dbf(path: Path, codepage: str) -> None:
    import dbf

    tbl = dbf.Table(
        str(path), "ID N(8,0); NAME C(30); AMOUNT N(10,2); ACTIVE L; DT D", codepage=codepage
    )
    tbl.open(mode=dbf.READ_WRITE)
    from datetime import date

    tbl.append((1, "Резонатор РК507", 1250.5, True, date(2026, 12, 1)))
    tbl.append((2, "Резонатор РК457", 980.0, False, date(2026, 12, 2)))
    tbl.close()


@pytest.fixture
def service_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "service.db"
    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    get_settings.cache_clear()
    yield db_path
    get_settings.cache_clear()


def _has_mdbtools() -> bool:
    return shutil.which("mdb-tables") is not None and shutil.which("mdb-export") is not None


def test_dbf_folder_to_sqlite_sync(service_db: Path, tmp_path: Path) -> None:
    """Папка .dbf -> подключение -> синхронизация в SQLite (cp1251)."""
    import dbf  # noqa: F401 - зависимость адаптера .dbf, проверяется на импорте

    dbf_dir = tmp_path / "dbf_cp1251"
    dbf_dir.mkdir()
    _seed_dbf(dbf_dir / "parts.dbf", codepage="cp1251")

    src_conn = create_connection(
        "it-dbf-src", "dbf", {"folder_path": str(dbf_dir), "encoding": "cp1251"}, db_path=service_db
    )
    target_file = tmp_path / "it_dbf_target.db"
    # Структура приёмника должна существовать до запуска синхронизации
    target_conn = sqlite3.connect(target_file)
    try:
        target_conn.execute(
            """
            CREATE TABLE parts (
                ID INT NOT NULL,
                NAME VARCHAR(30),
                AMOUNT NUMERIC(10, 2),
                ACTIVE BOOLEAN,
                DT DATE,
                PRIMARY KEY (ID)
            )
            """
        )
        target_conn.commit()
    finally:
        target_conn.close()
    dst_conn = create_connection(
        "it-dbf-dst", "sqlite", {"file_path": str(target_file)}, db_path=service_db
    )

    pool = ConnectionPoolManager()
    task = create_sync_task(
        name="it-dbf-sync",
        source={"connection_id": src_conn.id, "database": None, "table": "parts"},
        target={"connection_id": dst_conn.id, "database": None, "table": "parts"},
        mode="replace",
        key_columns=["ID"],
        db_path=service_db,
    )
    stats = run_sync(task, pool, db_path=service_db, user="it-test")
    assert stats["status"] == "ok"
    assert stats["inserted"] == 2

    check = sqlite3.connect(target_file)
    try:
        rows = check.execute(
            "SELECT ID, NAME, AMOUNT, ACTIVE, DT FROM parts ORDER BY ID"
        ).fetchall()
    finally:
        check.close()
    assert rows[0][1] == "Резонатор РК507"
    assert rows[1][1] == "Резонатор РК457"
    assert rows[0][2] == pytest.approx(1250.5)


def test_dbf_cp866_staging_roundtrip(service_db: Path, tmp_path: Path) -> None:
    """Импорт .dbf в кодировке cp866 в staging: кириллица не искажается."""
    dbf_dir = tmp_path / "dbf_cp866"
    dbf_dir.mkdir()
    _seed_dbf(dbf_dir / "notes.dbf", codepage="cp866")

    conn = create_connection(
        "it-dbf-866", "dbf", {"folder_path": str(dbf_dir), "encoding": "cp866"}, db_path=service_db
    )
    result = import_dbf_to_staging(conn.id)
    assert result["total_rows"] == 2
    assert result["tables"] == [{"table": "notes", "rows": 2}]

    staged = sqlite3.connect(result["file_path"])
    try:
        rows = staged.execute("SELECT ID, NAME, AMOUNT FROM notes ORDER BY ID").fetchall()
    finally:
        staged.close()
    assert rows[0][1] == "Резонатор РК507"
    assert rows[1][1] == "Резонатор РК457"
    assert rows[0][2] == pytest.approx(1250.5)


def test_dbf_write_roundtrip(tmp_path: Path) -> None:
    """Запись в .dbf через адаптер (insert_record) и обратное чтение (P4.2)."""
    dbf_dir = tmp_path / "dbf_write"
    dbf_dir.mkdir()
    _seed_dbf(dbf_dir / "ledger.dbf", codepage="cp1251")

    adapter = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=str(dbf_dir),
            params={"folder_path": str(dbf_dir), "encoding": "cp1251"},
        )
    )
    adapter.connect()
    try:
        adapter.insert_record(
            "ledger",
            {"ID": 3, "NAME": "Новая запись", "AMOUNT": 75.25, "ACTIVE": True, "DT": "2026-12-09"},
        )
        res = adapter.read_records("ledger")
        assert res.row_count == 3
        assert res.rows[-1][1] == "Новая запись"
    finally:
        adapter.close()


@pytest.mark.skipif(not _has_mdbtools(), reason="mdbtools не установлен (Linux)")
def test_mdb_mdbtools_connection_registered(service_db: Path, tmp_path: Path) -> None:
    """Чтение .mdb через mdbtools на Linux (P4.7): нужен файл-фикстура sample.mdb."""
    fixture = tmp_path / "sample.mdb"
    if not fixture.is_file():
        pytest.skip("Файл-фикстура sample.mdb не собрана (требуются mdb-tools и данные)")
    conn = create_connection("it-mdb-src", "mdb", {"file_path": str(fixture)}, db_path=service_db)
    assert conn.kind == "mdb"
    # Полное чтение .mdb покрыто в tests/unit/test_mdb_windows_pyodbc.py (Windows/ODBC).
