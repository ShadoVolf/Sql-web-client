"""Тесты архива ПСИ | Протоколы (вкладка «Архив ПСИ | Протоколы»).

Фикстура повторяет базу протоколов ПСИ: psidata (ProtNum, имя, дата,
результат) + psidatatemp (строки измерений по тому же ProtNum) и их
архивные таблицы. Авто-ключ разрешается в ProtNum - общий естественный
ключ таблиц (счетчики ID у таблиц свои). Проверяются: предпросмотр
протоколов, отправка в архив выбранных протоколов (строки обеих таблиц
по одному ключу, автонумерация ID архива, журнал operation_log),
пробный прогон без изменений, возврат из архива, таблица без
колонки-ключа пропускается, авто-создание архивных таблиц, ошибка при
отсутствии приемника (откат + error_log), read_only и предпросмотр
пустого архива.
"""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app

SCHEMA = """
CREATE TABLE psidata (
    ID INTEGER PRIMARY KEY,
    ProtNum INTEGER NOT NULL,
    Product TEXT,
    Date TEXT,
    Result TEXT
);
CREATE TABLE psidata_archive (
    ID INTEGER PRIMARY KEY,
    ProtNum INTEGER NOT NULL,
    Product TEXT,
    Date TEXT,
    Result TEXT
);
CREATE TABLE psidatatemp (
    ID INTEGER PRIMARY KEY,
    ProtNum INTEGER NOT NULL,
    Point INTEGER,
    Value REAL
);
CREATE TABLE psidatatemp_archive (
    ID INTEGER PRIMARY KEY,
    ProtNum INTEGER NOT NULL,
    Point INTEGER,
    Value REAL
);
"""

OLD_DATE = (datetime.now() - timedelta(days=730)).strftime("%Y-%m-%d")
FRESH_DATE = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")


def _prepare_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO psidata VALUES (?, ?, ?, ?, ?)",
            [
                (1, 501, "Изделие А", OLD_DATE, "passed"),
                (2, 502, "Изделие Б", OLD_DATE, "passed"),
                (3, 503, "Изделие В", FRESH_DATE, "in_work"),
                (4, 504, "Изделие Г", FRESH_DATE, "in_work"),
            ],
        )
        conn.executemany(
            "INSERT INTO psidatatemp VALUES (?, ?, ?, ?)",
            [
                (1, 501, 1, 10.5),
                (2, 501, 2, 11.0),
                (3, 502, 1, 20.0),
                (4, 503, 1, 30.0),
            ],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def psi_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    psi_db = tmp_path / "psi.db"
    _prepare_db(psi_db)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={"name": "psi", "kind": "sqlite", "params": {"file_path": str(psi_db)}},
        )
        assert resp.status_code == 201, resp.text
        yield {"client": client, "conn_id": resp.json()["id"], "db": psi_db}
    get_settings.cache_clear()


def _rows(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_preview_lists_protocols(psi_env: dict) -> None:
    """Предпросмотр: строки psidata, ключ - общий естественный (ProtNum)."""
    resp = psi_env["client"].post(
        f"/api/psi-archive/{psi_env['conn_id']}/preview",
        json={},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["direction"] == "archive"
    # PK psidata - счетчик ID: авто-ключ ищется среди общих колонок psidata и
    # psidatatemp - ProtNum связывает строки обеих таблиц
    assert body["key_column"] == "ProtNum"
    assert body["tables"] == [
        {"main": "psidata", "archive": "psidata_archive"},
        {"main": "psidatatemp", "archive": "psidatatemp_archive"},
    ]
    assert [item["row_id"] for item in body["candidates"]] == [501, 502, 503, 504]
    sample = body["candidates"][0]
    assert sample["display"]["Product"] == "Изделие А"
    # предпросмотр ничего не меняет
    assert _rows(psi_env["db"], "SELECT COUNT(*) FROM psidata") == [(4,)]


def test_archive_moves_both_tables_by_key(psi_env: dict) -> None:
    """Архивация выбранных: строки psidata И psidatatemp по одному ключу."""
    resp = psi_env["client"].post(
        f"/api/psi-archive/{psi_env['conn_id']}/archive",
        json={"row_ids": [501]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert body["failed"] == 0
    # протокол 501: 1 строка psidata + 2 строки psidatatemp
    assert body["rows"] == 3
    assert body["outcomes"][0]["tables"] == {"psidata": 1, "psidatatemp": 2}
    db = psi_env["db"]
    assert _rows(db, "SELECT COUNT(*) FROM psidata WHERE ProtNum = 501") == [(0,)]
    assert _rows(db, "SELECT COUNT(*) FROM psidata_archive WHERE ProtNum = 501") == [(1,)]
    assert _rows(db, "SELECT COUNT(*) FROM psidatatemp WHERE ProtNum = 501") == [(0,)]
    assert _rows(db, "SELECT COUNT(*) FROM psidatatemp_archive WHERE ProtNum = 501") == [(2,)]
    # остальные протоколы не тронуты
    assert _rows(db, "SELECT COUNT(*) FROM psidata") == [(3,)]
    assert _rows(db, "SELECT COUNT(*) FROM psidatatemp") == [(2,)]

    # Операция журналируется
    logs = psi_env["client"].get(
        "/api/logs/operations",
        params={"action": "psi_archive_archive", "limit": 10},
    )
    assert logs.status_code == 200
    items = logs.json()["items"]
    assert len(items) == 1
    assert items[0]["rows_affected"] == 3
    assert items[0]["status"] == "ok"


def test_archive_without_temp_rows(psi_env: dict) -> None:
    """Протокол без строк в psidatatemp (504): переносится только psidata."""
    resp = psi_env["client"].post(
        f"/api/psi-archive/{psi_env['conn_id']}/archive",
        json={"row_ids": [504]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert body["outcomes"][0]["tables"] == {"psidata": 1}
    db = psi_env["db"]
    assert _rows(db, "SELECT COUNT(*) FROM psidata_archive WHERE ProtNum = 504") == [(1,)]


def test_dry_run_reports_without_changes(psi_env: dict) -> None:
    """Пробный прогон: строки обеих таблиц без изменения БД."""
    resp = psi_env["client"].post(
        f"/api/psi-archive/{psi_env['conn_id']}/archive",
        json={"row_ids": [501, 504], "dry_run": True},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["dry_run"] is True
    assert body["moved"] == 0
    by_id = {str(item["row_id"]): item for item in body["outcomes"]}
    assert by_id["501"]["tables"] == {"psidata": 1, "psidatatemp": 2}
    assert by_id["504"]["tables"] == {"psidata": 1}
    assert _rows(psi_env["db"], "SELECT COUNT(*) FROM psidata") == [(4,)]
    assert _rows(psi_env["db"], "SELECT COUNT(*) FROM psidatatemp") == [(4,)]


def test_restore_moves_rows_back(psi_env: dict) -> None:
    """Возврат: строки обеих таблиц возвращаются и удаляются из архива."""
    client = psi_env["client"]
    resp = client.post(
        f"/api/psi-archive/{psi_env['conn_id']}/archive",
        json={"row_ids": [501]},
    )
    assert resp.status_code == 200
    # Возврат протокола 501 по естественному ключу ProtNum (авто)
    resp = client.post(
        f"/api/psi-archive/{psi_env['conn_id']}/restore",
        json={"row_ids": [501]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert body["failed"] == 0
    db = psi_env["db"]
    assert _rows(db, "SELECT COUNT(*) FROM psidata WHERE ProtNum = 501") == [(1,)]
    assert _rows(db, "SELECT COUNT(*) FROM psidatatemp WHERE ProtNum = 501") == [(2,)]
    assert _rows(db, "SELECT COUNT(*) FROM psidata_archive WHERE ProtNum = 501") == [(0,)]
    assert _rows(db, "SELECT COUNT(*) FROM psidatatemp_archive WHERE ProtNum = 501") == [(0,)]
    logs = client.get("/api/logs/operations", params={"action": "psi_archive_restore"})
    assert logs.status_code == 200
    assert len(logs.json()["items"]) == 1


def test_temp_table_without_key_skipped(psi_env: dict) -> None:
    """psidatatemp без колонки-ключа: пара пропускается, psidata переносится."""
    db = psi_env["db"]
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE psidatatemp")
    conn.execute("DROP TABLE psidatatemp_archive")
    conn.execute("CREATE TABLE psidatatemp (ID INTEGER PRIMARY KEY, Point INTEGER, Value REAL)")
    conn.execute("INSERT INTO psidatatemp VALUES (1, 7, 42.0)")
    conn.commit()
    conn.close()
    resp = psi_env["client"].post(
        f"/api/psi-archive/{psi_env['conn_id']}/archive",
        json={"row_ids": [501], "key_column": "ProtNum"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert body["outcomes"][0]["tables"] == {"psidata": 1}
    assert _rows(db, "SELECT COUNT(*) FROM psidatatemp") == [(1,)]


def test_auto_create_archives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """auto_create: обе архивные таблицы создаются по образцу основных."""
    psi_db = tmp_path / "psi2.db"
    conn = sqlite3.connect(psi_db)
    conn.executescript(
        """
        CREATE TABLE psidata (ID INTEGER PRIMARY KEY, ProtNum INTEGER, Product TEXT, Date TEXT, Result TEXT);
        CREATE TABLE psidatatemp (ID INTEGER PRIMARY KEY, ProtNum INTEGER, Point INTEGER, Value REAL);
        INSERT INTO psidata VALUES (1, 601, 'Изделие Д', '2026-01-01', 'passed');
        INSERT INTO psidatatemp VALUES (1, 601, 1, 5.5);
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={"name": "psi2", "kind": "sqlite", "params": {"file_path": str(psi_db)}},
        )
        assert resp.status_code == 201, resp.text
        conn_id = resp.json()["id"]
        resp = client.post(
            f"/api/psi-archive/{conn_id}/archive",
            json={"row_ids": [601], "auto_create": True},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["moved"] == 1
        assert body["failed"] == 0
        assert _rows(psi_db, "SELECT COUNT(*) FROM psidata_archive WHERE ProtNum = 601") == [(1,)]
        assert _rows(psi_db, "SELECT COUNT(*) FROM psidatatemp_archive WHERE ProtNum = 601") == [(1,)]
    get_settings.cache_clear()


def test_missing_archive_tables_fail_row(psi_env: dict) -> None:
    """Нет архивных таблиц и auto_create=False: ошибка, откат, error_log."""
    db = psi_env["db"]
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE psidata_archive")
    conn.execute("DROP TABLE psidatatemp_archive")
    conn.commit()
    conn.close()
    resp = psi_env["client"].post(
        f"/api/psi-archive/{psi_env['conn_id']}/archive",
        json={"row_ids": [501]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 0
    assert body["failed"] == 1
    assert "psidata_archive" in body["outcomes"][0]["error"]
    # транзакция откатилась: строки остались
    assert _rows(db, "SELECT COUNT(*) FROM psidata WHERE ProtNum = 501") == [(1,)]
    assert _rows(db, "SELECT COUNT(*) FROM psidatatemp WHERE ProtNum = 501") == [(2,)]
    errors = psi_env["client"].get("/api/logs/errors", params={"limit": 20})
    assert errors.status_code == 200
    assert any(
        "psi_archive" in (item.get("source") or "") for item in errors.json()["items"]
    )


def test_preview_restore_empty_archive(psi_env: dict) -> None:
    """Предпросмотр возврата без архивных таблиц: пустой список."""
    conn = sqlite3.connect(psi_env["db"])
    conn.execute("DROP TABLE psidata_archive")
    conn.commit()
    conn.close()
    resp = psi_env["client"].post(
        f"/api/psi-archive/{psi_env['conn_id']}/preview",
        json={"direction": "restore"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["candidates"] == []


def test_read_only_connection_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Подключение только для чтения отклоняет архивацию."""
    psi_db = tmp_path / "ro.db"
    _prepare_db(psi_db)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={
                "name": "psi-ro",
                "kind": "sqlite",
                "params": {"file_path": str(psi_db)},
                "read_only": True,
            },
        )
        assert resp.status_code == 201, resp.text
        conn_id = resp.json()["id"]
        resp = client.post(
            f"/api/psi-archive/{conn_id}/archive",
            json={"row_ids": [1]},
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "read_only_violation"
    get_settings.cache_clear()


def test_custom_table_names(psi_env: dict) -> None:
    """Переопределение таблиц: пары из пользовательских имен."""
    db = psi_env["db"]
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE "my psidata" (ID INTEGER PRIMARY KEY, ProtNum INTEGER, Product TEXT);
        CREATE TABLE "my psidata_archive" (ID INTEGER PRIMARY KEY, ProtNum INTEGER, Product TEXT);
        CREATE TABLE "my temp" (ID INTEGER PRIMARY KEY, ProtNum INTEGER, Point INTEGER);
        CREATE TABLE "my temp_archive" (ID INTEGER PRIMARY KEY, ProtNum INTEGER, Point INTEGER);
        INSERT INTO "my psidata" VALUES (1, 701, 'Изделие Е');
        INSERT INTO "my temp" VALUES (1, 701, 1);
        """
    )
    conn.commit()
    conn.close()
    resp = psi_env["client"].post(
        f"/api/psi-archive/{psi_env['conn_id']}/archive",
        json={
            "row_ids": [701],
            "tables": {
                "psidata": "my psidata",
                "psidata_archive": "my psidata_archive",
                "psidatatemp": "my temp",
                "psidatatemp_archive": "my temp_archive",
            },
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert body["tables"] == [
        {"main": "my psidata", "archive": "my psidata_archive"},
        {"main": "my temp", "archive": "my temp_archive"},
    ]
    assert body["outcomes"][0]["tables"] == {"my psidata": 1, "my temp": 1}
    assert _rows(db, 'SELECT COUNT(*) FROM "my psidata"') == [(0,)]
    assert _rows(db, 'SELECT COUNT(*) FROM "my temp_archive"') == [(1,)]
