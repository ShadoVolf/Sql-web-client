"""Тесты драйверной записи файлов установок в БД (Этап 19): журнал
driver_runs с очисткой, каталог драйверов и полный прогон KH7700/TTS100
(dbf -> sqlite-приемник), переопределение имен таблиц оператором,
запись в files/saunders/MS_Files, выбор оператором установки из
справочника machines (Machine = machines.IP, M_Type = machines.M_Type),
W2200/Saunders на mdb-фикстуре (если mdb недоступен - таблицы
пропускаются мягко)."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import dbf
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.errors import AppError
from app.main import create_app
from app.services.driver_write import (
    clear_driver_runs,
    delete_driver_run,
    get_driver_run,
    list_driver_runs,
    run_driver_write,
    try_start_driver_run,
)


def _seed_dbf(folder: Path, name: str = "people") -> None:
    tbl = dbf.Table(
        str(folder / f"{name}.dbf"),
        "ID N(8,0); NAME C(30); AMOUNT N(10,2); DT D",
        codepage="cp1251",
    )
    tbl.open(mode=dbf.READ_WRITE)
    tbl.append((1, "Иван", 100.5, date(2025, 2, 1)))
    tbl.append((2, "Ольга", 250.0, date(2025, 2, 2)))
    tbl.close()


def _seed_machines(db_file: Path) -> None:
    """Справочник установок приемника: оператор выбирает по Name,
    Machine = machines.IP, M_Type = machines.M_Type."""
    conn = sqlite3.connect(db_file)
    conn.execute(
        "CREATE TABLE machines ("
        "ID INTEGER PRIMARY KEY AUTOINCREMENT, Name TEXT, IP TEXT, M_Type INTEGER)"
    )
    conn.execute("INSERT INTO machines (Name, IP, M_Type) VALUES ('Kolinker-1', '192.168.1.50', 3)")
    conn.execute("INSERT INTO machines (Name, IP, M_Type) VALUES ('Transat-2', '192.168.1.51', 5)")
    conn.commit()
    conn.close()


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    service_db = tmp_path / "service.db"
    dbf_dir = tmp_path / "dbf_src"
    dbf_dir.mkdir()
    _seed_dbf(dbf_dir)
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("STAGING_DIR", str(tmp_path / "staging"))
    monkeypatch.setenv("BRIDGE_DIR", str(tmp_path / "bridge"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("LOGS_ENABLED", "false")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def _create_dbf_connection(client: TestClient, dbf_dir: Path) -> int:
    resp = client.post(
        "/api/connections",
        json={
            "name": "people",
            "kind": "dbf",
            "params": {"folder_path": str(dbf_dir), "encoding": "cp1251"},
            "read_only": True,
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


def _create_sqlite_connection(client: TestClient, db_file: Path, name: str = "target") -> int:
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE stub (id INTEGER)")
    conn.commit()
    conn.close()
    resp = client.post(
        "/api/connections",
        json={
            "name": name,
            "kind": "sqlite",
            "params": {"file_path": str(db_file)},
            "read_only": False,
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


# ---------- Каталог драйверов ----------


def test_drivers_catalog(client: TestClient) -> None:
    resp = client.get("/api/driver-write/drivers")
    assert resp.status_code == 200
    items = resp.json()["items"]
    keys = {item["key"] for item in items}
    assert {"kh7700", "tts100", "w2200", "saunders"} <= keys

    kh = next(item for item in items if item["key"] == "kh7700")
    assert kh["tables"]["data"] == "KH7700"
    assert kh["tables"]["files"] == "files"
    assert kh["tables"]["saunders"] == "saunders"
    assert kh["tables"]["ms_files"] == "MS_Files"

    w = next(item for item in items if item["key"] == "w2200")
    assert "runs_run_information" in w["tables"]
    assert w["tables"]["run_files"] == "Run_files"


def test_driver_tables_endpoint(client: TestClient) -> None:
    resp = client.get("/api/driver-write/drivers/tts100/tables")
    assert resp.status_code == 200
    assert resp.json()["tables"]["data"] == "TTS100"

    resp = client.get("/api/driver-write/drivers/unknown/tables")
    assert resp.status_code == 404


# ---------- Журнал driver_runs ----------


def test_driver_run_journal_and_clear(client: TestClient) -> None:
    service_db = Path(get_settings().database_path)
    monkey = pytest.MonkeyPatch()
    monkey.setenv("DATABASE_PATH", str(service_db))
    monkey.setenv("SCHEDULER_ENABLED", "false")
    monkey.setenv("LOGS_ENABLED", "false")
    get_settings.cache_clear()
    try:
        done_id = try_start_driver_run(
            driver="kh7700",
            file_connection_id=None,
            db_connection_id=None,
            file_table="people.dbf",
            user="bob",
        )
        from app.services.driver_write import finish_driver_run

        finish_driver_run(
            done_id,
            status="ok",
            message="готово",
            stats={"rows": 2, "tables_written": 4},
        )
        running_id = try_start_driver_run(
            driver="tts100",
            file_connection_id=None,
            db_connection_id=None,
            file_table="x.mdt",
            user="bob",
        )
        assert [r["id"] for r in list_driver_runs()] == [running_id, done_id]

        # Очистка: завершенный удален, выполняющийся сохранен
        result = clear_driver_runs()
        assert result["runs"] == 1
        assert result["kept_running"] == 1
        assert get_driver_run(running_id)["status"] == "running"

        # Удаление выполняющегося - 409, завершенного - ок
        with pytest.raises(AppError):
            delete_driver_run(running_id)
        finish_driver_run(running_id, status="stopped", message="остановлен")
        assert delete_driver_run(running_id) is True
        assert list_driver_runs() == []

        # REST: журнал пуст
        resp = client.get("/api/driver-write/runs")
        assert resp.status_code == 200 and resp.json()["items"] == []
    finally:
        monkey.undo()
        get_settings.cache_clear()


# ---------- Полный прогон KH7700: dbf -> sqlite ----------


def test_kh7700_run_creates_tables(client: TestClient, tmp_path: Path) -> None:
    import app.services.driver_write as dw
    from app.services.pool import ConnectionPoolManager

    monkey = pytest.MonkeyPatch()
    monkey.setattr(dw, "_resolve_db_connection", _sqlite_target_allow)
    try:
        dbf_dir = tmp_path / "dbf_src"
        target_db = tmp_path / "target.db"
        _seed_machines(target_db)
        file_conn_id = _create_dbf_connection(client, dbf_dir)
        db_conn_id = _create_sqlite_connection(client, target_db)

        # Переопределение имени таблицы данных оператором (тестовая база)
        overrides = {"data": "test_kh7700", "saunders": "test_saunders"}
        run_id = try_start_driver_run(
            driver="kh7700",
            file_connection_id=file_conn_id,
            db_connection_id=db_conn_id,
            file_table="people",
            user="carol",
        )
        result = run_driver_write(
            run_id=run_id,
            pool_manager=ConnectionPoolManager(),
            driver="kh7700",
            file_connection_id=file_conn_id,
            file_table="people",
            db_connection_id=db_conn_id,
            table_overrides=overrides,
            machine_name="Kolinker-1",
            user="carol",
        )
        assert result["status"] == "ok", result
        assert result["stats"]["rows"] == 2
        # Установка оператора в статистике прогона
        assert result["stats"]["machine_name"] == "Kolinker-1"
        assert result["stats"]["Machine"] == "192.168.1.50"
        assert result["stats"]["M_Type"] == 3
        # Созданы: таблица данных (с переопределенным именем), saunders,
        # files, MS_Files
        assert "test_kh7700" in result["stats"]["tables_created"]
        assert "test_saunders" in result["stats"]["tables_created"]
        assert "files" in result["stats"]["tables_created"]
        assert "MS_Files" in result["stats"]["tables_created"]
        assert result["stats"]["saunders_row"] is True
        assert result["stats"]["files_row"] is True
        assert result["stats"]["ms_files_row"] is True

        # Данные: строки с метаданными файла (addFilesData) и установкой
        # оператора: Machine = machines.IP, M_Type = machines.M_Type
        conn = sqlite3.connect(target_db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT ID, NAME, AMOUNT, DT, FileName, File_MD5, Machine, M_Type"
            " FROM test_kh7700 ORDER BY ID"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["NAME"] == "Иван"
        assert rows[0]["FileName"] == "people.dbf"
        assert rows[0]["Machine"] == "192.168.1.50"
        assert rows[0]["M_Type"] == 3
        assert len(rows[0]["File_MD5"]) == 32  # md5 hex

        # saunders: строка метаданных файла (Machine = IP установки)
        saunders = conn.execute(
            "SELECT FileName, Size, Machine, File_ID FROM test_saunders"
        ).fetchall()
        assert len(saunders) == 1
        assert saunders[0]["FileName"] == "people.dbf"
        assert saunders[0]["Size"] == Path(dbf_dir / "people.dbf").stat().st_size
        assert saunders[0]["Machine"] == "192.168.1.50"

        # files: флаг WriteBD=1, Machine_Type = machines.M_Type
        files_rows = conn.execute(
            "SELECT Name, MD5, WriteBD, Complete, Machine_Type FROM files"
        ).fetchall()
        assert len(files_rows) == 1
        assert files_rows[0]["WriteBD"] == "1"
        assert files_rows[0]["Complete"] == "1"
        assert int(files_rows[0]["Machine_Type"]) == 3

        # MS_Files: zip-копия данных (WriteToMSFiles) с установкой оператора
        ms_files = conn.execute(
            "SELECT FileName, File_MD5, Machine, M_Type, Data FROM MS_Files"
        ).fetchall()
        assert len(ms_files) == 1
        assert ms_files[0]["Machine"] == "192.168.1.50"
        assert int(ms_files[0]["M_Type"]) == 3
        assert ms_files[0]["Data"] is not None and len(ms_files[0]["Data"]) > 0
        conn.close()

        # Журнал прогона завершен со статистикой
        run = get_driver_run(run_id)
        assert run["status"] == "ok"
        assert run["stats"]["rows"] == 2
        clear_driver_runs()
    finally:
        monkey.undo()


def _sqlite_target_allow(connection_id: int):
    """Патч проверки приемника: движок драйвера диалектонезависим (sqlite)."""
    from app.services.connections import get_connection, get_connection_config

    stored = get_connection(connection_id)
    config = get_connection_config(connection_id)
    return stored, config


# ---------- REST запуск в фоне ----------


def test_driver_write_api_background(client: TestClient, tmp_path: Path) -> None:
    import time

    import app.services.driver_write as dw

    dbf_dir = tmp_path / "dbf_src"
    target_db = tmp_path / "target2.db"
    _seed_machines(target_db)
    file_conn_id = _create_dbf_connection(client, dbf_dir)
    db_conn_id = _create_sqlite_connection(client, target_db, name="target2")

    with pytest.MonkeyPatch.context() as monkey:
        monkey.setattr(dw, "_resolve_db_connection", _sqlite_target_allow)
        resp = client.post(
            "/api/driver-write/run",
            json={
                "driver": "tts100",
                "file_connection_id": file_conn_id,
                "file_table": "people",
                "db_connection_id": db_conn_id,
                "table_overrides": {"data": "test_tts100"},
                "machine_name": "Transat-2",
            },
        )
        assert resp.status_code == 202, resp.text
        run_id = resp.json()["run_id"]

    deadline = time.time() + 15
    data = None
    while time.time() < deadline:
        data = client.get(f"/api/driver-write/runs/{run_id}").json()
        if data["status"] != "running":
            break
        time.sleep(0.1)
    assert data["status"] == "ok", data
    assert data["stats"]["rows"] == 2
    assert "test_tts100" in data["stats"]["tables_created"]
    # Установка оператора в статистике: Machine = IP, M_Type = machines.M_Type
    assert data["stats"]["machine_name"] == "Transat-2"
    assert data["stats"]["Machine"] == "192.168.1.51"
    assert data["stats"]["M_Type"] == 5

    conn = sqlite3.connect(target_db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT Machine, M_Type FROM test_tts100 ORDER BY ID").fetchall()
    assert len(rows) == 2
    assert rows[0]["Machine"] == "192.168.1.51"
    assert rows[0]["M_Type"] == 5
    conn.close()

    # Живой лог прогона доступен
    live = client.get(f"/api/driver-write/live-logs/{run_id}").json()
    assert live["summary"]["status"] == "ok"
    assert any("запущен" in e["message"] for e in live["items"])
    assert any("Установка оператора" in e["message"] for e in live["items"])


# ---------- Справочник установок (Machine / M_Type) ----------


def test_driver_machines_endpoint(client: TestClient, tmp_path: Path) -> None:
    target_db = tmp_path / "machines_src.db"
    _seed_machines(target_db)
    db_conn_id = _create_sqlite_connection(client, target_db, name="machines_src")

    resp = client.get(f"/api/driver-write/machines?db_connection_id={db_conn_id}")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [m["name"] for m in items] == ["Kolinker-1", "Transat-2"]
    assert items[0]["ip"] == "192.168.1.50"
    assert items[0]["m_type"] == 3
    assert items[1]["ip"] == "192.168.1.51"
    assert items[1]["m_type"] == 5


def test_driver_machines_table_missing(client: TestClient, tmp_path: Path) -> None:
    target_db = tmp_path / "no_machines.db"
    db_conn_id = _create_sqlite_connection(client, target_db, name="no_machines")

    resp = client.get(f"/api/driver-write/machines?db_connection_id={db_conn_id}")
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"]["code"] == "machines_table_missing"


def test_driver_write_requires_machine_name(client: TestClient, tmp_path: Path) -> None:
    dbf_dir = tmp_path / "dbf_src"
    target_db = tmp_path / "target3.db"
    _seed_machines(target_db)
    file_conn_id = _create_dbf_connection(client, dbf_dir)
    db_conn_id = _create_sqlite_connection(client, target_db, name="target3")

    # KH7700 пишет колонки Machine/M_Type: без установки - 400 до запуска
    resp = client.post(
        "/api/driver-write/run",
        json={
            "driver": "kh7700",
            "file_connection_id": file_conn_id,
            "file_table": "people",
            "db_connection_id": db_conn_id,
        },
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "machine_not_selected"

    # то же на уровне сервиса: прогон завершается ошибкой
    from app.services.pool import ConnectionPoolManager

    run_id = try_start_driver_run(
        driver="kh7700",
        file_connection_id=file_conn_id,
        db_connection_id=db_conn_id,
        file_table="people",
        user="dave",
    )
    with pytest.raises(AppError) as exc_info:
        run_driver_write(
            run_id=run_id,
            pool_manager=ConnectionPoolManager(),
            driver="kh7700",
            file_connection_id=file_conn_id,
            file_table="people",
            db_connection_id=db_conn_id,
            user="dave",
        )
    assert exc_info.value.code == "machine_not_selected"
    assert get_driver_run(run_id)["status"] == "error"
    clear_driver_runs()


def test_driver_write_unknown_machine(client: TestClient, tmp_path: Path) -> None:
    import time

    import app.services.driver_write as dw

    dbf_dir = tmp_path / "dbf_src"
    target_db = tmp_path / "target4.db"
    _seed_machines(target_db)
    file_conn_id = _create_dbf_connection(client, dbf_dir)
    db_conn_id = _create_sqlite_connection(client, target_db, name="target4")

    with pytest.MonkeyPatch.context() as monkey:
        monkey.setattr(dw, "_resolve_db_connection", _sqlite_target_allow)
        resp = client.post(
            "/api/driver-write/run",
            json={
                "driver": "tts100",
                "file_connection_id": file_conn_id,
                "file_table": "people",
                "db_connection_id": db_conn_id,
                "machine_name": "Нет такой установки",
            },
        )
        assert resp.status_code == 202, resp.text
        run_id = resp.json()["run_id"]

    deadline = time.time() + 15
    data = None
    while time.time() < deadline:
        data = client.get(f"/api/driver-write/runs/{run_id}").json()
        if data["status"] != "running":
            break
        time.sleep(0.1)
    assert data["status"] == "error", data
    assert "не найдена" in data["message"]


# ---------- Неверные параметры ----------


def test_driver_write_rejects_unknown_driver(client: TestClient, tmp_path: Path) -> None:
    resp = client.post(
        "/api/driver-write/run",
        json={
            "driver": "unknown",
            "file_connection_id": 1,
            "file_table": "x",
            "db_connection_id": 1,
        },
    )
    assert resp.status_code == 400

    resp = client.post(
        "/api/driver-write/run",
        json={
            "driver": "kh7700",
            "file_connection_id": 999,
            "file_table": "x",
            "db_connection_id": 998,
        },
    )
    assert resp.status_code == 404


def test_kh7700_rejects_mdb_file_connection(client: TestClient, tmp_path: Path) -> None:
    from app.services.pool import ConnectionPoolManager

    dbf_dir = tmp_path / "dbf_src"
    file_conn_id = _create_dbf_connection(client, dbf_dir)
    # dbf-подключение под драйвер w2200 (ждет mdb) - ошибка вида источника
    run_id = try_start_driver_run(
        driver="w2200",
        file_connection_id=file_conn_id,
        db_connection_id=file_conn_id,
        file_table="people",
        user="eve",
    )
    with pytest.raises(AppError):
        run_driver_write(
            run_id=run_id,
            pool_manager=ConnectionPoolManager(),
            driver="w2200",
            file_connection_id=file_conn_id,
            file_table="people",
            db_connection_id=file_conn_id,
            user="eve",
        )
    assert get_driver_run(run_id)["status"] == "error"
    clear_driver_runs()
