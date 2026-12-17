"""Тесты доступа к .mdb на Windows через pyodbc и автоопределения платформы (P4.7)."""

from __future__ import annotations

import platform
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.adapters.base import ConnectionConfig, ReadOnlyViolationError, UnsupportedDriverError
from app.db.adapters.mdb_adapter import MdbAdapter, detect_mdb_backend
from app.main import create_app


class _FakeAccessCursor:
    def __init__(self, state: dict[str, list[list[object]]]) -> None:
        self._state = state
        self._rows: list[tuple[object, ...]] = []
        self.description: list[tuple[str]] | None = None
        self.rowcount = 0
        self.cancelled = False

    def tables(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(table_name="Clients", table_type="TABLE"),
            SimpleNamespace(table_name="MSysObjects", table_type="SYSTEM TABLE"),
        ]

    def primaryKeys(self, table: str = "") -> list[SimpleNamespace]:
        return [SimpleNamespace(column_name="ID")]

    def columns(self, table: str = "") -> list[SimpleNamespace]:
        return [
            SimpleNamespace(column_name="ID", type_name="COUNTER", column_size=4, nullable=0),
            SimpleNamespace(column_name="Name", type_name="VARCHAR", column_size=50, nullable=0),
        ]

    def statistics(self, table: str = "", unique: bool = False) -> list[SimpleNamespace]:
        return [SimpleNamespace(index_name="PrimaryKey", column_name="ID", non_unique=False)]

    def execute(self, sql: str, *params: object) -> _FakeAccessCursor:
        low = sql.strip().upper()
        if low.startswith("SELECT 1"):
            self.description = [("1",)]
            self._rows = [(1,)]
            return self
        if low.startswith("SELECT COUNT(*)"):
            self.description = [("total",)]
            self._rows = [(len(self._state["rows"]),)]
            return self
        if low.startswith("SELECT"):
            self.description = [("ID",), ("Name",)]
            self._rows = [tuple(r) for r in self._state["rows"]]
            return self
        if low.startswith("INSERT INTO"):
            self._state["rows"].append([params[0], params[1]])
            self.rowcount = 1
            return self
        if low.startswith("UPDATE"):
            for r in self._state["rows"]:
                if r[0] == params[1]:
                    r[1] = params[0]
                    self.rowcount = 1
            return self
        if low.startswith("DELETE"):
            before = len(self._state["rows"])
            self._state["rows"] = [r for r in self._state["rows"] if r[0] != params[0]]
            self.rowcount = before - len(self._state["rows"])
            return self
        return self

    def fetchone(self) -> tuple[object, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[object, ...]]:
        return list(self._rows)

    def cancel(self) -> None:
        self.cancelled = True

    def close(self) -> None:
        pass


class _FakeAccessConnection:
    def __init__(self, state: dict[str, list[list[object]]]) -> None:
        self.state = state
        self.autocommit = True
        self.committed = False
        self.rolled_back = False

    def cursor(self) -> _FakeAccessCursor:
        return _FakeAccessCursor(self.state)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        pass


def test_platform_autodetect_and_missing_access_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Этап 16: авто-выбор бэкенда - первый доступный из pyodbc -> mdbtools -> python."""
    from app.db.adapters import mdb_adapter

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(mdb_adapter, "_pyodbc_access_available", lambda: True)
    monkeypatch.setattr(mdb_adapter, "_mdbtools_available", lambda: True)
    monkeypatch.setattr(mdb_adapter, "_access_parser_available", lambda: True)
    assert detect_mdb_backend() == "pyodbc"  # приоритет: полный доступ (Windows)

    monkeypatch.setattr(mdb_adapter, "_pyodbc_access_available", lambda: False)
    assert detect_mdb_backend() == "mdbtools"  # затем системные mdbtools (Linux)

    monkeypatch.setattr(mdb_adapter, "_mdbtools_available", lambda: False)
    assert detect_mdb_backend() == "python"  # затем чистый Python (access-parser)

    # Явные предпочтения имеют приоритет независимо от доступности
    assert detect_mdb_backend("pyodbc") == "pyodbc"
    assert detect_mdb_backend("mdbtools") == "mdbtools"
    assert detect_mdb_backend("python") == "python"
    assert detect_mdb_backend("pure") == "python"

    # Ничего не установлено: платформенный вариант, дающий понятную ошибку установки
    monkeypatch.setattr(mdb_adapter, "_access_parser_available", lambda: False)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    assert detect_mdb_backend() == "mdbtools"
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    assert detect_mdb_backend() == "pyodbc"

    # pyodbc есть, но ODBC-драйвера Access нет -> понятная ошибка драйвера
    mdb_file = tmp_path / "win.mdb"
    mdb_file.write_bytes(b"Standard Jet DB")
    fake_pyodbc = SimpleNamespace(drivers=lambda: ["SQL Server"])
    monkeypatch.setitem(sys.modules, "pyodbc", fake_pyodbc)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    adapter = MdbAdapter(
        ConnectionConfig(
            kind="mdb",
            file_path=str(mdb_file),
            params={"mdb_backend": "pyodbc"},
        )
    )
    with pytest.raises(UnsupportedDriverError):
        adapter.connect()


def test_windows_pyodbc_full_read_write_and_capabilities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    mdb_file = tmp_path / "access_win.mdb"
    mdb_file.write_bytes(b"Standard Jet DB")

    state: dict[str, list[list[object]]] = {"rows": [[1, "Иван"], [2, "Анна"]]}
    captured_conn_strs: list[str] = []

    def _fake_connect(conn_str: str, **_kwargs: object) -> _FakeAccessConnection:
        captured_conn_strs.append(conn_str)
        return _FakeAccessConnection(state)

    fake_pyodbc = SimpleNamespace(
        drivers=lambda: ["Microsoft Access Driver (*.mdb, *.accdb)"],
        connect=_fake_connect,
    )
    monkeypatch.setitem(sys.modules, "pyodbc", fake_pyodbc)
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    adapter = MdbAdapter(ConnectionConfig(kind="mdb", file_path=str(mdb_file), read_only=False))
    test_res = adapter.test_connection()
    assert test_res.ok is True
    assert "pyodbc" in (test_res.server_version or "")
    assert "Microsoft Access Driver" in captured_conn_strs[0]

    assert [t.name for t in adapter.list_tables()] == ["Clients"]
    cols = adapter.list_columns("Clients")
    assert cols[0].name == "ID" and cols[0].primary_key is True

    # Чтение + пагинация (LIMIT/OFFSET -> срез)
    sel = adapter.select('SELECT "ID", "Name" FROM "Clients" LIMIT ? OFFSET ?', [1, 1])
    assert sel.rows == [[2, "Анна"]]
    assert sel.truncated is False

    # Полный доступ на запись: INSERT / UPDATE / DELETE + транзакции
    adapter.begin()
    ins = adapter.execute('INSERT INTO "Clients" ("ID", "Name") VALUES (?, ?)', [3, "Олег"])
    assert ins.row_count == 1
    upd = adapter.execute('UPDATE "Clients" SET "Name" = ? WHERE "ID" = ?', ["Олег П.", 3])
    assert upd.row_count == 1
    dele = adapter.execute('DELETE FROM "Clients" WHERE "ID" = ?', [2])
    assert dele.row_count == 1
    adapter.commit()
    assert state["rows"] == [[1, "Иван"], [3, "Олег П."]]
    adapter.close()

    # В режиме read_only запись запрещена даже на Windows
    ro = MdbAdapter(ConnectionConfig(kind="mdb", file_path=str(mdb_file), read_only=True))
    ro.connect()
    with pytest.raises(ReadOnlyViolationError):
        ro.execute("DELETE FROM Clients")
    ro.close()

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            caps = client.get("/api/files/mdb/capabilities")
            assert caps.status_code == 200
            body = caps.json()
            assert body["backend"] == "pyodbc"
            assert body["read_write_supported"] is True
            assert body["available"] is True
    finally:
        get_settings.cache_clear()
