"""Тесты новых файловых режимов подключений (этап 11).

- SQLite: режим папки - каждый файл .db/.sqlite в каталоге ATTACH-ится как
  отдельная база, дерево показывает файлы как базы (P11.1).
- DBF: режим одного файла - подключение указывает .dbf, в списке одна таблица (P11.2).
- MDB: режим папки - файлы .mdb как базы, чтение через зеркало, запись запрещена (P11.3).
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import dbf
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.adapters.base import ConnectionConfig, ReadOnlyViolationError
from app.db.adapters.dbf_adapter import DbfAdapter
from app.db.adapters.mdb_adapter import MdbAdapter
from app.db.adapters.sqlite import SQLiteAdapter
from app.main import create_app


def _make_sqlite_db(path: Path, tables: dict[str, list[tuple]]) -> None:
    conn = sqlite3.connect(path)
    try:
        for ddl, rows in tables.items():
            conn.execute(ddl)
            if rows:
                conn.executemany(
                    f"INSERT INTO {ddl.split()[2]} VALUES ({', '.join('?' * len(rows[0]))})",
                    rows,
                )
        conn.commit()
    finally:
        conn.close()


# ---------------- P11.1: SQLite - режим папки ----------------


def test_sqlite_folder_mode_lists_files_as_databases(tmp_path: Path) -> None:
    folder = tmp_path / "sqlite-folder"
    folder.mkdir()
    _make_sqlite_db(
        folder / "base.db",
        {
            "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)": [(1, "Иван"), (2, "Ольга")],
        },
    )
    _make_sqlite_db(
        folder / "orders.sqlite",
        {"CREATE TABLE orders (id INTEGER PRIMARY KEY, total REAL)": [(10, 99.5)]},
    )
    (folder / "readme.txt").write_text("не файл БД")

    adapter = SQLiteAdapter(ConnectionConfig(kind="sqlite", params={"folder_path": str(folder)}))
    adapter.connect()
    try:
        assert adapter.is_folder_mode is True
        res = adapter.test_connection()
        assert res.ok is True
        assert "папка, файлов: 2" in (res.server_version or "")

        # Файлы папки показываются как базы данных
        assert adapter.list_databases() == ["base.db", "orders.sqlite"]

        tables = adapter.list_tables(database="base.db")
        assert [t.name for t in tables] == ["users"]

        cols = adapter.list_columns("users", database="base.db")
        assert cols[0].name == "id"
        assert cols[0].primary_key is True

        # Чтение с квалифицированным именем "файл"."таблица"
        rows = adapter.select('SELECT name FROM "base.db"."users" ORDER BY id')
        assert rows.rows == [["Иван"], ["Ольга"]]

        # Запись попадает в файл на диске
        adapter.execute('INSERT INTO "base.db"."users" (id, name) VALUES (3, ?)', ["Пётр"])
        check = sqlite3.connect(folder / "base.db")
        assert check.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 3
        check.close()
    finally:
        adapter.close()


def test_sqlite_folder_mode_read_only_and_new_files(tmp_path: Path) -> None:
    folder = tmp_path / "sqlite-ro"
    folder.mkdir()
    _make_sqlite_db(
        folder / "a.db",
        {"CREATE TABLE t (id INTEGER)": [(1,)]},
    )

    ro = SQLiteAdapter(
        ConnectionConfig(kind="sqlite", params={"folder_path": str(folder)}, read_only=True)
    )
    ro.connect()
    try:
        assert ro.select('SELECT id FROM "a.db"."t"').rows == [[1]]
        with pytest.raises(ReadOnlyViolationError):
            ro.execute('INSERT INTO "a.db"."t" (id) VALUES (2)')

        # Новый файл в папке подхватывается без переподключения
        _make_sqlite_db(folder / "b.db3", {"CREATE TABLE u (id INTEGER)": [(7,)]})
        assert ro.list_databases() == ["a.db", "b.db3"]
        assert ro.select('SELECT id FROM "b.db3"."u"').rows == [[7]]

        # Удаленный файл скрывается из списка баз
        (folder / "b.db3").unlink()
        assert ro.list_databases() == ["a.db"]
    finally:
        ro.close()


def test_sqlite_folder_connection_api_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service_db = tmp_path / "service.db"
    folder = tmp_path / "sqlite-api"
    folder.mkdir()
    _make_sqlite_db(
        folder / "main-data.db",
        {"CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)": [(1, "Иван")]},
    )
    _make_sqlite_db(
        folder / "archive.sqlite3",
        {"CREATE TABLE logs (id INTEGER)": []},
    )

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            created = client.post(
                "/api/connections",
                json={
                    "name": "sqlite-folder",
                    "kind": "sqlite",
                    "params": {"folder_path": str(folder)},
                },
            )
            assert created.status_code == 201
            conn_id = created.json()["id"]

            tree = client.get(f"/api/connections/{conn_id}/tree").json()
            databases = [d["database"] for d in tree["databases"]]
            assert databases == ["archive.sqlite3", "main-data.db"]

            tables = client.get(
                f"/api/connections/{conn_id}/tables", params={"database": "main-data.db"}
            ).json()
            assert [t["name"] for t in tables] == ["users"]

            read = client.post(
                f"/api/connections/{conn_id}/rows",
                json={"table": "users", "database": "main-data.db", "page": 1, "page_size": 10},
            )
            assert read.status_code == 200
            assert read.json()["rows"][0]["name"] == "Иван"
    finally:
        get_settings.cache_clear()


# ---------------- P11.2: DBF - режим одного файла ----------------


def _seed_dbf(path: Path, codepage: str = "cp1251") -> None:
    tbl = dbf.Table(str(path), "ID N(8,0); NAME C(30)", codepage=codepage)
    tbl.open(mode=dbf.READ_WRITE)
    tbl.append((1, "Иван"))
    tbl.append((2, "Ольга"))
    tbl.close()


def test_dbf_single_file_mode(tmp_path: Path) -> None:
    dbf_dir = tmp_path / "dbf"
    dbf_dir.mkdir()
    _seed_dbf(dbf_dir / "people.dbf")
    _seed_dbf(dbf_dir / "other.dbf")

    adapter = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=str(dbf_dir / "people.dbf"),
            params={"folder_path": str(dbf_dir / "people.dbf"), "encoding": "cp1251"},
        )
    )
    adapter.connect()
    try:
        assert adapter.single_file is not None
        tables = adapter.list_tables()
        # В режиме файла видна только одна таблица - сам файл
        assert [t.name for t in tables] == ["people"]

        res = adapter.select('SELECT "NAME" FROM "people" ORDER BY "ID"')
        assert res.rows == [["Иван"], ["Ольга"]]
    finally:
        adapter.close()


def test_dbf_single_file_mode_via_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service_db = tmp_path / "service.db"
    dbf_dir = tmp_path / "dbf_api"
    dbf_dir.mkdir()
    _seed_dbf(dbf_dir / "clients.dbf", codepage="cp866")

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            created = client.post(
                "/api/connections",
                json={
                    "name": "dbf-one-file",
                    "kind": "dbf",
                    "params": {"folder_path": str(dbf_dir / "clients.dbf"), "encoding": "cp866"},
                },
            )
            assert created.status_code == 201
            conn_id = created.json()["id"]

            tables = client.get(f"/api/connections/{conn_id}/tables").json()
            assert [t["name"] for t in tables] == ["clients"]

            read = client.post(
                f"/api/connections/{conn_id}/rows",
                json={"table": "clients", "page": 1, "page_size": 10},
            )
            assert read.status_code == 200
            assert read.json()["rows"][0]["NAME"] == "Иван"
    finally:
        get_settings.cache_clear()


# ---------------- P11.3: MDB - режим папки ----------------

_ALPHA_DDL = """
CREATE TABLE [Customers]
 (
    [ID] INTEGER NOT NULL,
    [CompanyName] VARCHAR (80) NOT NULL,
    PRIMARY KEY ([ID])
 );
"""

_BETA_DDL = """
CREATE TABLE [Orders]
 (
    [OrderID] INTEGER PRIMARY KEY,
    [Total] DOUBLE
 );
"""


def _mock_mdbtools_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    """mdbtools отвечает данными в зависимости от файла .mdb."""
    monkeypatch.setattr(shutil, "which", lambda tool: f"/usr/bin/{tool}")

    def _fake_run(args: list[str], **_kwargs: object) -> SimpleNamespace:
        cmd = args[0]
        if cmd == "mdb-tables":
            if Path(args[-1]).name == "alpha.mdb":
                return SimpleNamespace(returncode=0, stdout="Customers\nMSysObjects\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="Orders\nMSysObjects\n", stderr="")
        if cmd == "mdb-schema":
            if Path(args[-2] if args[1] == "-T" else args[1]).name == "alpha.mdb":
                return SimpleNamespace(returncode=0, stdout=_ALPHA_DDL, stderr="")
            return SimpleNamespace(returncode=0, stdout=_BETA_DDL, stderr="")
        if cmd == "mdb-export":
            tbl = args[-1]
            if tbl == "Customers":
                csv_out = "ID,CompanyName\n1,ООО Альфа\n2,ЗАО Бета\n"
            else:
                csv_out = "OrderID,Total\n10,500.25\n"
            return SimpleNamespace(returncode=0, stdout=csv_out, stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="unknown")

    monkeypatch.setattr(subprocess, "run", _fake_run)


def test_mdb_folder_mode_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "mdb-folder"
    folder.mkdir()
    (folder / "alpha.mdb").write_bytes(b"Standard Jet DB")
    (folder / "beta.mdb").write_bytes(b"Standard Jet DB")
    (folder / "notes.txt").write_text("не .mdb")
    _mock_mdbtools_folder(monkeypatch)

    adapter = MdbAdapter(ConnectionConfig(kind="mdb", params={"folder_path": str(folder)}))
    adapter.connect()
    try:
        assert adapter.is_folder_mode is True
        res = adapter.test_connection()
        assert res.ok is True
        assert "файлов: 2" in (res.server_version or "")

        # Файлы - это базы данных
        assert adapter.list_databases() == ["alpha.mdb", "beta.mdb"]

        # Таблицы одного файла
        tables = adapter.list_tables(database="alpha.mdb")
        assert [t.name for t in tables] == ["Customers"]
        assert tables[0].schema == "alpha.mdb"

        # Колонки таблицы из выбранного файла
        cols = adapter.list_columns("Customers", database="alpha.mdb")
        assert [c.name for c in cols] == ["ID", "CompanyName"]
        assert cols[0].primary_key is True

        # Полный список (стaging): имена с префиксом файла
        merged = adapter.list_tables()
        assert [t.name for t in merged] == ["alpha.mdb.Customers", "beta.mdb.Orders"]

        # Чтение таблицы по имени с префиксом файла (путь staging-импорта)
        headers, rows = adapter.read_table_data("alpha.mdb.Customers")
        assert headers == ["ID", "CompanyName"]
        assert rows[0][1] == "ООО Альфа"

        # SELECT через зеркало с квалифицированным именем "файл"."таблица"
        qres = adapter.select(
            'SELECT "CompanyName" FROM "alpha.mdb"."Customers" WHERE "ID" = ?', [1]
        )
        assert qres.rows == [["ООО Альфа"]]

        # Запись в режиме папки запрещена
        with pytest.raises(ReadOnlyViolationError):
            adapter.execute('DELETE FROM "alpha.mdb"."Customers"')
    finally:
        adapter.close()


def test_mdb_folder_mode_api_tree_and_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service_db = tmp_path / "service.db"
    folder = tmp_path / "mdb-folder-api"
    folder.mkdir()
    (folder / "alpha.mdb").write_bytes(b"Standard Jet DB")
    (folder / "beta.mdb").write_bytes(b"Standard Jet DB")
    _mock_mdbtools_folder(monkeypatch)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            created = client.post(
                "/api/connections",
                json={"name": "mdb-folder", "kind": "mdb", "params": {"folder_path": str(folder)}},
            )
            assert created.status_code == 201
            conn_id = created.json()["id"]

            tree = client.get(f"/api/connections/{conn_id}/tree").json()
            assert [d["database"] for d in tree["databases"]] == ["alpha.mdb", "beta.mdb"]
            assert [t["name"] for t in tree["databases"][0]["tables"]] == ["Customers"]
            assert [t["name"] for t in tree["databases"][1]["tables"]] == ["Orders"]

            read = client.post(
                f"/api/connections/{conn_id}/rows",
                json={"table": "Customers", "database": "alpha.mdb", "page": 1, "page_size": 10},
            )
            assert read.status_code == 200
            assert read.json()["rows"][0]["CompanyName"] == "ООО Альфа"
    finally:
        get_settings.cache_clear()


def test_connection_validation_file_or_folder(tmp_path: Path) -> None:
    """Валидация: dbf/sqlite/mdb требуют файл или папку в параметрах."""
    from app.core.errors import AppError
    from app.services.connections import create_connection

    for kind in ("sqlite", "mdb", "dbf"):
        with pytest.raises(AppError) as exc:
            create_connection(name=f"{kind}-empty", kind=kind, params={})
        assert exc.value.http_status == 400
