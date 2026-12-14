"""Тесты архивации файлов установок (вкладка «Архив файлов», Transat_Archive).

Фикстура повторяет базу измерений (machines/saunders/files + таблицы данных
transat/TTS100/crystal data с архивами). Проверяются: предпросмотр кандидатов
(старше N месяцев, оставить N свежих), отправка в архив (перенос строк в
<таблица>_archive, флаг Archive = 1 в saunders/files, журнал operation_log),
возврат из архива, ошибки одного файла (error_log + продолжение прогона) и
задание планировщика типа file_archive (создание, payload, прогон).
"""

import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app

SCHEMA = """
CREATE TABLE machines (
    ID INTEGER PRIMARY KEY,
    Name TEXT NOT NULL,
    Function TEXT,
    IP TEXT,
    Type TEXT,
    Serial_N TEXT,
    M_Type TEXT,
    PoverKa INTEGER,
    Call_Date TEXT
);
CREATE TABLE saunders (
    File_ID INTEGER PRIMARY KEY,
    FileName TEXT,
    Date TEXT,
    Machine TEXT,
    Archive INTEGER
);
CREATE TABLE files (
    ID INTEGER PRIMARY KEY,
    Name TEXT,
    Machine_Type INTEGER,
    Archive INTEGER,
    Size INTEGER
);
CREATE TABLE transat (
    ID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    Machine TEXT,
    FileName TEXT,
    Size INTEGER
);
CREATE TABLE tts100_archive (
    ID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    Machine TEXT,
    FileName TEXT,
    Size INTEGER
);
CREATE TABLE TTS100 (
    ID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    Machine TEXT,
    FileName TEXT,
    Size INTEGER
);
-- TTS100_archive не создается: в SQLite имена таблиц нечувствительны к
-- регистру, TTS100_archive совпадает с tts100_archive (дедупликация пар)
CREATE TABLE "crystal data" (
    RecordID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    Name TEXT,
    Size INTEGER
);
CREATE TABLE "crystal data_archive" (
    RecordID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    Name TEXT,
    Size INTEGER
);
"""

MACHINES = """
INSERT INTO machines VALUES
    (1, 'Установка T-1', 'Measure', '192.168.1.20', 'Transat', 'SN001', 'A', 365, '2026-06-01'),
    (2, 'Установка W-1', 'Measure', '192.168.1.30', 'W2200', 'SN002', 'B', 120, '2026-03-01'),
    (3, 'Установка K-1', 'Measure', '192.168.1.40', 'KH7700', 'SN003', 'C', NULL, NULL);
"""

# Даты: файл 201/202 - старые (2 года назад), 203 - свежий (вчера);
# W2200: 301 старый, 302 свежий; K-1: 401 без строк данных
OLD_DATE = (datetime.now() - timedelta(days=730)).strftime("%Y-%m-%d")
FRESH_DATE = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")


def _prepare_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA + MACHINES)
        conn.executemany(
            "INSERT INTO saunders VALUES (?, ?, ?, ?, ?)",
            [
                (201, "T201.mdt", OLD_DATE, "192.168.1.20", 0),
                (202, "T202.mdt", OLD_DATE, "192.168.1.20", 0),
                (203, "T203.mdt", FRESH_DATE, "192.168.1.20", 0),
                (301, "W301.mdb", OLD_DATE, "192.168.1.30", 0),
                (302, "W302.mdb", FRESH_DATE, "192.168.1.30", 0),
                (401, "K401.dbf", OLD_DATE, "192.168.1.40", 0),
                (402, "K402.dbf", FRESH_DATE, "192.168.1.40", 0),
            ],
        )
        conn.executemany(
            "INSERT INTO files VALUES (?, ?, ?, ?, ?)",
            [
                (201, "T201.mdt", 1, 0, 1234),
                (202, "T202.mdt", 1, 0, 2345),
                (203, "T203.mdt", 1, 0, 3456),
                (301, "W301.mdb", 2, 0, 4567),
                (302, "W302.mdb", 2, 0, 5678),
                (401, "K401.dbf", 3, 0, 6789),
                (402, "K402.dbf", 3, 0, 7890),
            ],
        )
        conn.executemany(
            "INSERT INTO transat VALUES (?, ?, ?, ?, ?)",
            [
                (1, 201, "192.168.1.20", "T201.mdt", 100),
                (2, 201, "192.168.1.20", "T201.mdt", 101),
                (3, 202, "192.168.1.20", "T202.mdt", 200),
                (4, 203, "192.168.1.20", "T203.mdt", 300),
            ],
        )
        # Данные драйвера TTS100: строки 201 лежат в TTS100, не в transat
        conn.execute("INSERT INTO TTS100 VALUES (1, 201, '192.168.1.20', 'T201.mdt', 50)")
        conn.execute("INSERT INTO TTS100 VALUES (2, 203, '192.168.1.20', 'T203.mdt', 60)")
        conn.executemany(
            'INSERT INTO "crystal data" VALUES (?, ?, ?, ?)',
            [
                (1, 301, "XL301", 10),
                (2, 301, "XL301b", 11),
                (3, 302, "XL302", 12),
            ],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def archive_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    measure_db = tmp_path / "coordinator.db"
    _prepare_db(measure_db)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={"name": "measure", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
        )
        assert resp.status_code == 201, resp.text
        yield {"client": client, "conn_id": resp.json()["id"], "db": measure_db}
    get_settings.cache_clear()


def _rows(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_preview_older_than_and_keep_last(archive_env: dict) -> None:
    """Предпросмотр: старше 12 месяцев за пределами 1 свежего файла установки."""
    resp = archive_env["client"].post(
        f"/api/file-archive/{archive_env['conn_id']}/preview",
        json={"older_than_months": 12, "keep_last": 1},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # T-1: 203 защищен (свежий), 201/202 старые; W-1: 302 защищен, 301 старый;
    # K-1: 402 защищен, 401 старый (данных нет - переносится только флаг).
    # Порядок: по установке, затем File_ID (K-1 < T-1 < W-1)
    assert [item["file_id"] for item in body["candidates"]] == [401, 201, 202, 301]
    sample = next(item for item in body["candidates"] if item["file_id"] == 201)
    assert sample["machine_name"] == "Установка T-1"
    assert sample["machine_type"] == "Transat"
    assert "старше" in sample["reason"]
    assert body["dry_run"] is True
    # предпросмотр ничего не меняет
    assert _rows(archive_env["db"], "SELECT COUNT(*) FROM transat")[0][0] == 4


def test_preview_restore_direction(archive_env: dict) -> None:
    """Предпросмотр возврата: только архивные файлы (Archive <> 0)."""
    conn = sqlite3.connect(archive_env["db"])
    conn.execute("UPDATE saunders SET Archive = 1 WHERE File_ID = 202")
    conn.commit()
    conn.close()
    resp = archive_env["client"].post(
        f"/api/file-archive/{archive_env['conn_id']}/preview",
        json={"direction": "restore"},
    )
    assert resp.status_code == 200, resp.text
    assert [item["file_id"] for item in resp.json()["candidates"]] == [202]


def test_archive_moves_rows_and_sets_flags(archive_env: dict) -> None:
    """Архивация: строки в _archive, флаг Archive = 1, запись в operation_log."""
    resp = archive_env["client"].post(
        f"/api/file-archive/{archive_env['conn_id']}/archive",
        json={"older_than_months": 12, "keep_last": 1},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 4
    assert body["failed"] == 0
    assert body["dry_run"] is False

    db = archive_env["db"]
    # 201: строки из transat (2) и TTS100 (1) -> общий архив tts100_archive
    assert _rows(db, "SELECT COUNT(*) FROM transat WHERE File_ID = 201") == [(0,)]
    assert _rows(db, "SELECT COUNT(*) FROM tts100_archive WHERE File_ID = 201") == [(3,)]
    assert _rows(db, "SELECT COUNT(*) FROM TTS100 WHERE File_ID = 201") == [(0,)]
    # 203 (свежий) не тронут
    assert _rows(db, "SELECT COUNT(*) FROM transat WHERE File_ID = 203") == [(1,)]
    # Saunders: все таблицы файла (crystal data -> crystal data_archive)
    assert _rows(db, 'SELECT COUNT(*) FROM "crystal data" WHERE File_ID = 301') == [(0,)]
    assert _rows(db, 'SELECT COUNT(*) FROM "crystal data_archive" WHERE File_ID = 301') == [(2,)]
    # Флаги журнала и метаданных (402 свежий - защищен keep_last)
    assert _rows(db, "SELECT Archive FROM saunders WHERE File_ID IN (201, 202, 301, 401)") == [
        (1,),
        (1,),
        (1,),
        (1,),
    ]
    assert _rows(db, "SELECT Archive FROM saunders WHERE File_ID = 203") == [(0,)]
    assert _rows(db, "SELECT Archive FROM saunders WHERE File_ID = 402") == [(0,)]
    assert _rows(db, "SELECT Archive FROM files WHERE ID = 201") == [(1,)]

    # Операция журналируется
    logs = archive_env["client"].get(
        "/api/logs/operations",
        params={"action": "file_archive_archive", "limit": 10},
    )
    assert logs.status_code == 200
    items = logs.json()["items"]
    assert len(items) == 1
    assert items[0]["rows_affected"] == body["rows"]
    assert items[0]["status"] == "ok"

    # Данные архивного файла читаются из архивной таблицы (measure_files)
    detail = archive_env["client"].get(
        f"/api/measure-files/{archive_env['conn_id']}/files/201"
    )
    assert detail.status_code == 200
    assert detail.json()["archive"] == 1
    assert detail.json()["data_table"] == "tts100_archive"


def test_archive_manual_file_ids(archive_env: dict) -> None:
    """Ручной режим: явный список File_ID без возрастного фильтра."""
    resp = archive_env["client"].post(
        f"/api/file-archive/{archive_env['conn_id']}/archive",
        json={"file_ids": [203]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert _rows(archive_env["db"], "SELECT Archive FROM saunders WHERE File_ID = 203") == [(1,)]


def test_restore_moves_rows_back(archive_env: dict) -> None:
    """Возврат из архива: строки в основных таблицах, флаг Archive = 0."""
    client = archive_env["client"]
    resp = client.post(
        f"/api/file-archive/{archive_env['conn_id']}/archive",
        json={"older_than_months": 12, "keep_last": 1},
    )
    assert resp.status_code == 200
    # Возврат одного файла (201) вручную
    resp = client.post(
        f"/api/file-archive/{archive_env['conn_id']}/restore",
        json={"file_ids": [201]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 1
    assert body["failed"] == 0
    db = archive_env["db"]
    # строки вернулись в transat (пара TTS100_archive -> TTS100 дедуплицирована
    # с tts100_archive -> transat: все 3 строки идут в классическую таблицу)
    assert _rows(db, "SELECT COUNT(*) FROM transat WHERE File_ID = 201") == [(3,)]
    assert _rows(db, "SELECT COUNT(*) FROM tts100_archive WHERE File_ID = 201") == [(0,)]
    assert _rows(db, "SELECT Archive FROM saunders WHERE File_ID = 201") == [(0,)]
    assert _rows(db, "SELECT Archive FROM files WHERE ID = 201") == [(0,)]
    # Остальные архивные остаются в архиве
    assert _rows(db, "SELECT Archive FROM saunders WHERE File_ID = 202") == [(1,)]

    # Возврат всех архивных по фильтру установки
    resp = client.post(
        f"/api/file-archive/{archive_env['conn_id']}/restore",
        json={"machine_name": "Установка T-1"},
    )
    assert resp.status_code == 200
    assert resp.json()["moved"] == 1  # только 202
    assert _rows(db, "SELECT Archive FROM saunders WHERE File_ID = 202") == [(0,)]

    logs = client.get("/api/logs/operations", params={"action": "file_archive_restore"})
    assert logs.status_code == 200
    assert len(logs.json()["items"]) == 2


def test_archive_failure_logged_and_continues(archive_env: dict) -> None:
    """Ошибка одного файла: откат только его транзакции, прогон продолжается.

    Убираем архивную таблицу Saunders - файл 301 падает с file_archive_table_missing,
    остальные перемещаются; ошибка пишется в error_log.
    """
    db = archive_env["db"]
    conn = sqlite3.connect(db)
    conn.execute('DROP TABLE "crystal data_archive"')
    conn.commit()
    conn.close()

    resp = archive_env["client"].post(
        f"/api/file-archive/{archive_env['conn_id']}/archive",
        json={"older_than_months": 12, "keep_last": 1},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["moved"] == 3
    assert body["failed"] == 1
    failed = next(item for item in body["outcomes"] if not item["moved"])
    assert failed["file_id"] == 301
    assert "crystal data_archive" in failed["error"]

    # Данные упавшего файла не тронуты (транзакция откатилась)
    assert _rows(db, 'SELECT COUNT(*) FROM "crystal data" WHERE File_ID = 301') == [(2,)]
    assert _rows(db, "SELECT Archive FROM saunders WHERE File_ID = 301") == [(0,)]

    # Ошибка пишется в error_log (источник file_archive.archive)
    errors = archive_env["client"].get("/api/logs/errors", params={"limit": 20})
    assert errors.status_code == 200
    items = errors.json()["items"]
    assert any(
        item["source"] == "file_archive.archive" and "301" in str(item["context"]) for item in items
    )


def test_archive_auto_create_archive_table(archive_env: dict) -> None:
    """auto_create: недостающая таблица _archive создается по образцу основной."""
    db = archive_env["db"]
    conn = sqlite3.connect(db)
    conn.execute('DROP TABLE "crystal data_archive"')
    conn.commit()
    conn.close()
    resp = archive_env["client"].post(
        f"/api/file-archive/{archive_env['conn_id']}/archive",
        json={"older_than_months": 12, "keep_last": 1, "auto_create": True},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["failed"] == 0
    assert _rows(db, 'SELECT COUNT(*) FROM "crystal data_archive" WHERE File_ID = 301') == [(2,)]


def test_archive_read_only_connection_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Подключение только для чтения отклоняет архивацию."""
    measure_db = tmp_path / "ro.db"
    _prepare_db(measure_db)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={
                "name": "measure-ro",
                "kind": "sqlite",
                "params": {"file_path": str(measure_db)},
                "read_only": True,
            },
        )
        assert resp.status_code == 201, resp.text
        conn_id = resp.json()["id"]
        resp = client.post(
            f"/api/file-archive/{conn_id}/archive",
            json={"older_than_months": 12, "keep_last": 1},
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "read_only_violation"
    get_settings.cache_clear()


def _wait_run_finished(client: TestClient, job_id: int, run_id: int, timeout: float = 20.0) -> dict:
    """Ждет завершения фонового запуска задания (ручной запуск - 202 + async)."""
    deadline = datetime.now() + timedelta(seconds=timeout)
    while datetime.now() < deadline:
        runs = client.get(f"/api/jobs/{job_id}/runs").json()
        run = next((item for item in runs if item["id"] == run_id), None)
        if run and run["status"] != "running":
            return run
        time.sleep(0.1)
    raise AssertionError("Запуск задания не завершился за отведенное время")


def test_file_archive_job_created_and_runs(archive_env: dict) -> None:
    """Задание file_archive: создание, payload, ручной прогон со сводкой."""
    client = archive_env["client"]
    conn_id = archive_env["conn_id"]

    # Без ограничений отбора задание отклоняется
    resp = client.post(
        "/api/jobs",
        json={
            "name": "Архив без параметров",
            "type": "file_archive",
            "connection_id": conn_id,
            "payload": {},
            "schedule_type": "interval",
            "schedule_value": "86400",
        },
    )
    assert resp.status_code == 400, resp.text

    # Корректное задание
    resp = client.post(
        "/api/jobs",
        json={
            "name": "Ночная архивация",
            "type": "file_archive",
            "connection_id": conn_id,
            "payload": {"older_than_months": 12, "keep_last": 1},
            "schedule_type": "cron",
            "schedule_value": "0 3 * * *",
        },
    )
    assert resp.status_code == 201, resp.text
    job = resp.json()
    assert job["type"] == "file_archive"
    assert job["payload"]["older_than_months"] == 12
    assert job["next_run"]

    # Ручной прогон: файлы уходят в архив, сводка в job_runs (202 + фон)
    resp = client.post(f"/api/jobs/{job['id']}/run")
    assert resp.status_code == 202, resp.text
    run_id = resp.json()["run_id"]
    run = _wait_run_finished(client, job["id"], run_id)
    assert run["status"] == "ok"
    assert run["stats"]["moved"] == 4
    assert run["stats"]["failed"] == 0
    assert _rows(archive_env["db"], "SELECT Archive FROM saunders WHERE File_ID = 201") == [(1,)]

    # Повторный прогон: кандидатов нет - статус ok, moved = 0
    resp = client.post(f"/api/jobs/{job['id']}/run")
    assert resp.status_code == 202
    run_id = resp.json()["run_id"]
    run = _wait_run_finished(client, job["id"], run_id)
    assert run["status"] == "ok"
    assert run["stats"]["moved"] == 0


def test_file_archive_job_requires_table_connection(
    archive_env: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Задание file_archive требует подключение БД табличного типа."""
    import dbf

    dbf_path = tmp_path / "table.dbf"
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service2.db"))
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        # пустая dbf-таблица
        table = dbf.Table(str(dbf_path), "name C(10); value N(5,0)")
        table.open(mode=dbf.READ_WRITE)
        table.close()
        resp = client.post(
            "/api/connections",
            json={"name": "dbf-src", "kind": "dbf", "params": {"file_path": str(dbf_path)}},
        )
        assert resp.status_code == 201, resp.text
        resp = client.post(
            "/api/jobs",
            json={
                "name": "Архив на dbf",
                "type": "file_archive",
                "connection_id": resp.json()["id"],
                "payload": {"older_than_months": 12},
                "schedule_type": "interval",
                "schedule_value": "86400",
            },
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_job_connection"
    get_settings.cache_clear()
