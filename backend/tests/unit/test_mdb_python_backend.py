"""Тесты чистого Python-бэкенда Access (access-parser) и расширений .qcc/.run (Этап 16).

Чтение .mdb работает без pyodbc/Microsoft Access Database Engine и без системных
утилит mdbtools - через пакет access-parser с зеркалированием в SQLite.
Проверяются: список таблиц, колонки, первичный ключ, строки, SELECT через зеркало,
режим папки с нестандартными расширениями .qcc/.run, авто-фолбэк бэкенда
(сценарий Windows без Access Engine) и загрузка файла .qcc на сервер.

Файл tests/fixtures/access_sample.mdb - тестовая база Jet4 из репозитория
access-parser (https://github.com/ClarotyICS/access_parser, Apache-2.0).
"""

from __future__ import annotations

import io
import platform
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.adapters import mdb_adapter
from app.db.adapters.base import ConnectionConfig, ReadOnlyViolationError, UnsupportedDriverError
from app.db.adapters.mdb_adapter import (
    MDB_FILE_EXTENSIONS,
    MdbAdapter,
    _jet_column_type,
    _normalize_parser_value,
    detect_mdb_backend,
    get_mdb_capabilities,
    scan_mdb_folder,
)
from app.main import create_app

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "access_sample.mdb"

try:
    import access_parser  # noqa: F401

    HAS_ACCESS_PARSER = True
except ImportError:
    HAS_ACCESS_PARSER = False

requires_parser = pytest.mark.skipif(
    not HAS_ACCESS_PARSER, reason="access-parser не установлен (pip install access-parser)"
)
requires_fixture = pytest.mark.skipif(
    not FIXTURE.is_file(), reason="отсутствует tests/fixtures/access_sample.mdb"
)


# ---------------- Чистые функции нормализации (без внешних зависимостей) ----------------


def test_jet_column_type_mapping() -> None:
    """Приведение типов колонок Jet к нормализованному виду."""
    assert _jet_column_type(0x04, 4, 4) == ("INTEGER", None)
    assert _jet_column_type(0x01, 1, 4) == ("BOOLEAN", None)
    assert _jet_column_type(0x07, 8, 4) == ("REAL", None)
    assert _jet_column_type(0x05, 8, 4) == ("NUMERIC", None)
    assert _jet_column_type(0x08, 8, 4) == ("DATETIME", None)
    # Jet4: текст 510 байт UTF-16 -> VARCHAR(255)
    assert _jet_column_type(0x0A, 510, 4) == ("VARCHAR(255)", 255)
    # Jet3: длина текста в байтах совпадает с символами
    assert _jet_column_type(0x0A, 80, 3) == ("VARCHAR(80)", 80)
    assert _jet_column_type(0x0B, 0, 4) == ("BLOB", None)
    assert _jet_column_type(0x09, 100, 4) == ("BLOB", 100)
    assert _jet_column_type(0x11, 17, 4) == ("NUMERIC", None)
    # Неизвестный тип трактуется как текст
    assert _jet_column_type(0x99, None, 4) == ("TEXT", None)


def test_normalize_parser_value() -> None:
    """Значения access-parser приводятся к типам, безопасным для SQLite."""
    assert _normalize_parser_value(datetime(2020, 7, 5, 14, 29, 3, 135000)) == (
        "2020-07-05 14:29:03.135000"
    )
    assert _normalize_parser_value(date(2025, 1, 10)) == "2025-01-10"
    assert _normalize_parser_value(Decimal("12.5")) == 12.5
    assert _normalize_parser_value("текст") == "текст"
    assert _normalize_parser_value(b"\x00\x01") == b"\x00\x01"
    assert _normalize_parser_value(None) is None
    assert _normalize_parser_value(42) == 42


def test_access_extensions_include_qcc_and_run() -> None:
    """Этап 16: .qcc и .run считаются файлами Access во всех режимах."""
    assert MDB_FILE_EXTENSIONS == {".mdb", ".accdb", ".qcc", ".run"}

    from app.services.mdb_upload import ALLOWED_MDB_EXTENSIONS

    assert ALLOWED_MDB_EXTENSIONS == MDB_FILE_EXTENSIONS


def test_scan_mdb_folder_picks_qcc_run(tmp_path: Path) -> None:
    """Скан папки находит .mdb/.accdb/.qcc/.run (в любом регистре), остальные файлы игнорирует."""
    for name in ("alpha.mdb", "b.accdb", "c.qcc", "d.run", "e.MDB", "notes.txt", "f.accdb.bak"):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "subdir.qcc").mkdir()

    found = [p.name for p in scan_mdb_folder(tmp_path)]
    assert found == ["alpha.mdb", "b.accdb", "c.qcc", "d.run", "e.MDB"]


def test_missing_access_parser_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Без access-parser подключение выдает понятную ошибку установки (Этап 16)."""
    mdb_file = tmp_path / "demo.mdb"
    mdb_file.write_bytes(b"Standard Jet DB")

    def _no_import() -> None:
        raise UnsupportedDriverError(
            "Пакет access-parser не установлен (pip install access-parser)."
        )

    monkeypatch.setattr(mdb_adapter, "_import_access_parser", _no_import)

    adapter = MdbAdapter(
        ConnectionConfig(
            kind="mdb",
            file_path=str(mdb_file),
            params={"mdb_backend": "python"},
        )
    )
    with pytest.raises(UnsupportedDriverError) as exc:
        adapter.connect()
    assert "access-parser" in str(exc.value)


# ---------------- Чтение реального файла через чистый Python ----------------


@requires_parser
@requires_fixture
def test_python_backend_reads_real_file() -> None:
    """Полное чтение .mdb без pyodbc и mdbtools: таблицы, колонки, PK, строки, SELECT."""
    adapter = MdbAdapter(
        ConnectionConfig(
            kind="mdb",
            file_path=str(FIXTURE),
            params={"mdb_backend": "python"},
            read_only=True,
        )
    )
    try:
        assert adapter.backend == "python"

        res = adapter.test_connection()
        assert res.ok is True
        assert "python/access-parser" in (res.server_version or "")
        assert "таблиц: 2" in (res.server_version or "")

        tables = [t.name for t in adapter.list_tables()]
        assert "ClarotyTable" in tables
        # Системные таблицы MSys не показываются
        assert all(not t.startswith("MSys") for t in tables)

        # Имя таблицы без учета регистра
        cols = adapter.list_columns("clarotytable")
        assert [c.name for c in cols] == ["ID", "Field1", "Field2", "Field3"]
        assert cols[0].data_type == "INTEGER"
        assert cols[0].primary_key is True
        assert cols[0].nullable is False
        assert cols[1].data_type == "VARCHAR(255)"
        assert cols[1].primary_key is False

        idx = adapter.get_indexes("ClarotyTable")
        assert len(idx) == 1
        assert idx[0].primary is True and idx[0].columns == ["ID"]

        headers, rows = adapter.read_table_data("ClarotyTable")
        assert headers == ["ID", "Field1", "Field2", "Field3"]
        assert rows == [
            [1, "test", "Claroty", "ICS!"],
            [2, "test2", "Claroty", None],
        ]

        # SELECT работает через зеркало в памяти: параметры, фильтр, агрегаты
        sel = adapter.select('SELECT "ID", "Field1" FROM "ClarotyTable" WHERE "ID" = ?', [2])
        assert sel.columns == ["ID", "Field1"]
        assert sel.rows == [[2, "test2"]]

        cnt = adapter.select('SELECT COUNT(*) AS cnt FROM "ClarotyTable"')
        assert cnt.rows == [[2]]
    finally:
        adapter.close()


@requires_fixture
@requires_parser
def test_read_table_with_pseudo_database_no_such_table_fixed() -> None:
    """Этап 17: чтение таблицы через read_table с database="mdb" (псевдобаза
    из list_databases, как ее передает фронтенд по клику в дереве) не должно
    падать с «Ошибка чтения MDB: no such table: mdb.<имя>» (дефект Этапа 16)."""
    from app.services.tables import read_table

    adapter = MdbAdapter(
        ConnectionConfig(
            kind="mdb",
            file_path=str(FIXTURE),
            params={"mdb_backend": "python"},
            read_only=True,
        )
    )
    try:
        assert adapter.list_databases() == ["mdb"]
        page = read_table(
            adapter,
            kind="mdb",
            table="ClarotyTable",
            database="mdb",  # фронтенд передает псевдобазу из дерева источников
            page=1,
            page_size=50,
        )
        assert page.total == 2
        assert [c.name for c in page.columns] == ["ID", "Field1", "Field2", "Field3"]
        assert len(page.rows) == 2
        assert page.rows[0]["Field1"] == "test"
    finally:
        adapter.close()


@requires_parser
@requires_fixture
def test_python_backend_read_only_writes_blocked() -> None:
    """Чистый Python-бэкенд - только чтение, запись запрещена с понятной ошибкой."""
    adapter = MdbAdapter(
        ConnectionConfig(
            kind="mdb",
            file_path=str(FIXTURE),
            params={"mdb_backend": "python"},
            read_only=False,
        )
    )
    try:
        adapter.connect()
        with pytest.raises(ReadOnlyViolationError) as exc:
            adapter.execute("DELETE FROM ClarotyTable")
        assert "access-parser" in str(exc.value)
        with pytest.raises(ReadOnlyViolationError):
            adapter.execute_script("DELETE FROM ClarotyTable;")
    finally:
        adapter.close()


@requires_parser
@requires_fixture
def test_python_backend_folder_with_qcc_and_run(tmp_path: Path) -> None:
    """Режим папки: файлы .qcc и .run - полноправные базы Access (Этап 16)."""
    import shutil

    folder = tmp_path / "access-folder"
    folder.mkdir()
    shutil.copy(FIXTURE, folder / "alpha.qcc")
    shutil.copy(FIXTURE, folder / "beta.run")
    (folder / "notes.txt").write_text("не база")

    adapter = MdbAdapter(
        ConnectionConfig(
            kind="mdb",
            params={"folder_path": str(folder), "mdb_backend": "python"},
        )
    )
    try:
        assert adapter.backend == "python"
        assert adapter.is_folder_mode is True

        res = adapter.test_connection()
        assert res.ok is True
        assert "файлов: 2" in (res.server_version or "")

        assert adapter.list_databases() == ["alpha.qcc", "beta.run"]

        tables = adapter.list_tables(database="alpha.qcc")
        assert "ClarotyTable" in [t.name for t in tables]

        merged = [t.name for t in adapter.list_tables()]
        assert "alpha.qcc.ClarotyTable" in merged
        assert "beta.run.ClarotyTable" in merged

        headers, rows = adapter.read_table_data("beta.run.ClarotyTable")
        assert headers == ["ID", "Field1", "Field2", "Field3"]
        assert rows[0][1] == "test"

        # SELECT через зеркало с квалифицированным именем "файл"."таблица"
        sel = adapter.select('SELECT "Field1" FROM "alpha.qcc"."ClarotyTable" WHERE "ID" = ?', [1])
        assert sel.rows == [["test"]]

        # Запись в режиме папки запрещена
        with pytest.raises(ReadOnlyViolationError):
            adapter.execute('DELETE FROM "alpha.qcc"."ClarotyTable"')
    finally:
        adapter.close()


@requires_parser
@requires_fixture
def test_auto_fallback_to_python_on_windows_without_access_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сценарий бага Этапа 16: Windows без pyodbc и Access Engine -> авто-фолбэк на python.

    Раньше detect_mdb_backend() на Windows всегда возвращал pyodbc, и открытие .mdb
    падало с «Драйвер pyodbc не установлен. Установите pyodbc и Microsoft Access
    Database Engine». Теперь авто-режим выбирает первый доступный бэкенд.
    """
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(mdb_adapter, "_pyodbc_access_available", lambda: False)
    monkeypatch.setattr(mdb_adapter, "_mdbtools_available", lambda: False)
    monkeypatch.setattr(mdb_adapter, "_access_parser_available", lambda: True)

    assert detect_mdb_backend() == "python"
    assert detect_mdb_backend("auto") == "python"

    caps = get_mdb_capabilities()
    assert caps["backend"] == "python"
    assert caps["available"] is True
    assert caps["read_write_supported"] is False
    assert caps["driver"] == "access-parser (чистый Python)"
    # Полная карта бэкендов для интерфейса
    assert set(caps["backends"]) == {"pyodbc", "mdbtools", "python"}
    assert caps["backends"]["python"]["available"] is True

    # Подключение создается и работает без pyodbc/Access Engine
    adapter = MdbAdapter(ConnectionConfig(kind="mdb", file_path=str(FIXTURE)))
    try:
        assert adapter.backend == "python"
        res = adapter.test_connection()
        assert res.ok is True
    finally:
        adapter.close()


def test_upload_accepts_qcc_and_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Загрузка через API принимает .qcc и .run как файлы Access (Этап 16)."""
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
            limits = client.get("/api/files/mdb/limits").json()
            assert limits["allowed_extensions"] == [".accdb", ".mdb", ".qcc", ".run"]

            payload = (
                FIXTURE.read_bytes() if FIXTURE.is_file() else b"Standard Jet DB" + b"\x00" * 512
            )
            for name in ("schema.qcc", "params.run"):
                resp = client.post(
                    "/api/files/mdb/upload",
                    files={"file": (name, io.BytesIO(payload), "application/octet-stream")},
                    data={"read_only": "true"},
                )
                assert resp.status_code == 200, resp.text
                body = resp.json()
                # Автоимя по имени файла (Этап 15)
                assert body["connection_name"] == Path(name).stem
                assert body["file_path"].endswith(Path(name).suffix)

            bad_ext = client.post(
                "/api/files/mdb/upload",
                files={"file": ("notes.txt", b"nope", "text/plain")},
            )
            assert bad_ext.status_code == 400
            assert bad_ext.json()["error"]["code"] == "invalid_file_extension"
    finally:
        get_settings.cache_clear()
