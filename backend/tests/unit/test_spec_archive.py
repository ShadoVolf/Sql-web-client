"""Тесты архива спецификаций (вкладка «Архив спецификаций», Transat_Archive).

Фикстура повторяет базу со спецификациями: specification (SpecID, имя,
дата, версия) + specification_archive. Проверяются: предпросмотр карточек
(автоопределение ключа), отправка в архив ТОЛЬКО выбранных спецификаций
(перенос строк, автонумерация ID архива, журнал operation_log), пробный
прогон без изменений, возврат из архива, авто-создание архивной таблицы,
ошибки (нет таблицы-приемника, нет колонки-ключа, пустой выбор, read_only)
и предпросмотр пустого архива.
"""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app

SCHEMA = """
CREATE TABLE specification (
    ID INTEGER PRIMARY KEY,
    SpecID INTEGER NOT NULL,
    Name TEXT,
    Version TEXT,
    Date TEXT,
    Status TEXT
);
CREATE TABLE specification_archive (
    ID INTEGER PRIMARY KEY,
    SpecID INTEGER NOT NULL,
    Name TEXT,
    Version TEXT,
    Date TEXT,
    Status TEXT
);
"""

OLD_DATE = (datetime.now() - timedelta(days=730)).strftime("%Y-%m-%d")
FRESH_DATE = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")


def _prepare_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO specification VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 101, "SPEC-101 ТЧХ", "v1", OLD_DATE, "closed"),
                (2, 102, "SPEC-102 КНД", "v3", OLD_DATE, "closed"),
                (3, 103, "SPEC-103 ТЧХ", "v1", FRESH_DATE, "active"),
                (4, 104, "SPEC-104 СТУ", "v2", FRESH_DATE, "active"),
            ],
        )
        conn.executemany(
            "INSERT INTO specification_archive VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 90, "SPEC-090 (архив)", "v1", "2019-05-01", "archived"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def spec_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    spec_db = tmp_path / "specs.db"
    _prepare_db(spec_db)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={"name": "specs", "kind": "sqlite", "params": {"file_path": str(spec_db)}},
        )
        assert resp.status_code == 201, resp.text
        yield {"client": client, "conn_id": resp.json()["id"], "db": spec_db}
    get_settings.cache_clear()


def _rows(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_preview_lists_rows_with_auto_key(spec_env: dict) -> None:
    """Предпросмотр: строки specification, ключ автоопределен (ID - PK)."""
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/preview",
        json={},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["direction"] == "archive"
    assert body["key_column"] == "ID"
    assert body["tables"] == [{"main": "specification", "archive": "specification_archive"}]
    assert [item["row_id"] for item in body["candidates"]] == [1, 2, 3, 4]
    sample = body["candidates"][0]
    assert sample["display"]["Name"] == "SPEC-101 ТЧХ"
    # предпросмотр ничего не меняет
    assert _rows(spec_env["db"], "SELECT COUNT(*) FROM specification") == [(4,)]


def test_preview_restore_lists_archive_rows(spec_env: dict) -> None:
    """Предпросмотр возврата: строки архивной таблицы."""
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/preview",
        json={"direction": "restore"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [item["row_id"] for item in body["candidates"]] == [1]
    assert body["candidates"][0]["display"]["Name"] == "SPEC-090 (архив)"


def test_preview_restore_empty_archive(spec_env: dict) -> None:
    """Предпросмотр возврата без архивной таблицы: пустой список кандидатов."""
    conn = sqlite3.connect(spec_env["db"])
    conn.execute("DROP TABLE specification_archive")
    conn.commit()
    conn.close()
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/preview",
        json={"direction": "restore"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["candidates"] == []


def test_archive_selected_rows_only(spec_env: dict) -> None:
    """Архивация выбранных: строки в specification_archive, выбор только отмеченных."""
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/archive",
        json={"row_ids": [1, 2]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 2
    assert body["failed"] == 0
    assert body["rows"] == 2
    db = spec_env["db"]
    # выбранные ушли в архив, ID архива назначает свои (не 1/2 основной)
    assert _rows(db, "SELECT COUNT(*) FROM specification") == [(2,)]
    assert _rows(db, "SELECT SpecID, Name FROM specification_archive WHERE SpecID = 101") == [
        (101, "SPEC-101 ТЧХ")
    ]
    assert _rows(db, "SELECT COUNT(*) FROM specification_archive") == [(3,)]
    # невыбранные не тронуты
    assert _rows(db, "SELECT SpecID FROM specification ORDER BY SpecID") == [(103,), (104,)]

    # Операция журналируется
    logs = spec_env["client"].get(
        "/api/logs/operations",
        params={"action": "spec_archive_archive", "limit": 10},
    )
    assert logs.status_code == 200
    items = logs.json()["items"]
    assert len(items) == 1
    assert items[0]["rows_affected"] == 2
    assert items[0]["status"] == "ok"
    assert "specification" in items[0]["object"]
    assert "row_ids" in items[0]["details"]


def test_dry_run_reports_without_changes(spec_env: dict) -> None:
    """Пробный прогон: количество строк по таблицам без изменения БД."""
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/archive",
        json={"row_ids": [1, 3, 999], "dry_run": True},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["dry_run"] is True
    assert body["moved"] == 0
    by_id = {str(item["row_id"]): item for item in body["outcomes"]}
    assert by_id["1"]["tables"] == {"specification": 1}
    assert by_id["3"]["tables"] == {"specification": 1}
    # 999 - таких строк нет
    assert "не найдены" in by_id["999"]["error"]
    assert body["failed"] == 1
    assert _rows(spec_env["db"], "SELECT COUNT(*) FROM specification") == [(4,)]


def test_restore_moves_rows_back(spec_env: dict) -> None:
    """Возврат: строки возвращаются в specification и удаляются из архива."""
    client = spec_env["client"]
    resp = client.post(
        f"/api/spec-archive/{spec_env['conn_id']}/archive",
        json={"row_ids": [1]},
    )
    assert resp.status_code == 200
    resp = client.post(
        f"/api/spec-archive/{spec_env['conn_id']}/restore",
        json={"row_ids": [101], "key_column": "SpecID"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert body["failed"] == 0
    db = spec_env["db"]
    assert _rows(db, "SELECT COUNT(*) FROM specification WHERE SpecID = 101") == [(1,)]
    assert _rows(db, "SELECT COUNT(*) FROM specification_archive WHERE SpecID = 101") == [(0,)]
    logs = client.get("/api/logs/operations", params={"action": "spec_archive_restore"})
    assert logs.status_code == 200
    assert len(logs.json()["items"]) == 1


def test_archive_auto_creates_table(spec_env: dict) -> None:
    """auto_create: архивная таблица создается по образцу основной."""
    db = spec_env["db"]
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE specification_archive")
    conn.commit()
    conn.close()
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/archive",
        json={"row_ids": [1], "auto_create": True},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert _rows(db, "SELECT COUNT(*) FROM specification_archive WHERE SpecID = 101") == [(1,)]
    assert _rows(db, "SELECT COUNT(*) FROM specification") == [(3,)]


def test_archive_missing_target_fails_row(spec_env: dict) -> None:
    """Нет архивной таблицы и auto_create=False: ошибка строки, откат, error_log."""
    db = spec_env["db"]
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE specification_archive")
    conn.commit()
    conn.close()
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/archive",
        json={"row_ids": [1, 2]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 0
    assert body["failed"] == 2
    assert "specification_archive" in body["outcomes"][0]["error"]
    # транзакции откатились: строки остались в основной таблице
    assert _rows(db, "SELECT COUNT(*) FROM specification") == [(4,)]
    errors = spec_env["client"].get("/api/logs/errors", params={"limit": 20})
    assert errors.status_code == 200
    assert any("spec_archive" in (item.get("source") or "") for item in errors.json()["items"])


def test_archive_read_only_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Подключение только для чтения отклоняет архивацию."""
    spec_db = tmp_path / "ro.db"
    _prepare_db(spec_db)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={
                "name": "specs-ro",
                "kind": "sqlite",
                "params": {"file_path": str(spec_db)},
                "read_only": True,
            },
        )
        assert resp.status_code == 201, resp.text
        conn_id = resp.json()["id"]
        resp = client.post(
            f"/api/spec-archive/{conn_id}/archive",
            json={"row_ids": [1]},
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "read_only_violation"
    get_settings.cache_clear()


def test_archive_requires_row_ids(spec_env: dict) -> None:
    """Пустой выбор: в архив идут только выбранные строки - 400."""
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/archive",
        json={"row_ids": []},
    )
    assert resp.status_code == 422, resp.text  # min_length=1 в Pydantic


def test_archive_wrong_key_column(spec_env: dict) -> None:
    """Явная колонка-ключ отсутствует: понятная ошибка 400."""
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/archive",
        json={"row_ids": [1], "key_column": "SpecNum"},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "row_archive_key_missing"


def test_preview_missing_main_table(spec_env: dict) -> None:
    """Основная таблица не найдена: 404 с именем таблицы."""
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/preview",
        json={"tables": {"specification": "no_such_table"}},
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"]["code"] == "row_archive_table_missing"


def test_archive_custom_table_names(spec_env: dict) -> None:
    """Переопределение таблиц: другая таблица пары «main -> archive»."""
    db = spec_env["db"]
    conn = sqlite3.connect(db)
    conn.executescript(
        'CREATE TABLE "my specs" (ID INTEGER PRIMARY KEY, SpecID INTEGER, Name TEXT);'
        'CREATE TABLE "my specs_archive" (ID INTEGER PRIMARY KEY, SpecID INTEGER, Name TEXT);'
    )
    conn.execute('INSERT INTO "my specs" VALUES (1, 555, "SPEC-555")')
    conn.commit()
    conn.close()
    resp = spec_env["client"].post(
        f"/api/spec-archive/{spec_env['conn_id']}/archive",
        json={
            "row_ids": [1],
            "tables": {"specification": "my specs", "archive": "my specs_archive"},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert body["tables"] == [{"main": "my specs", "archive": "my specs_archive"}]
    assert _rows(db, 'SELECT SpecID FROM "my specs_archive"') == [(555,)]
    assert _rows(db, 'SELECT COUNT(*) FROM "my specs"') == [(0,)]
