"""Тесты Этапа 25: экспорт файла измерений в формат его установки и
удаление всех данных файла из БД строго по File_ID.

Фикстура повторяет структуру драйверной записи (Этап 19): machines /
saunders / files + таблицы данных установок (KH7700, transat, TTS100,
6 таблиц Saunders, tch2200) и копия MS_Files. Проверяется, что:

- нативный экспорт выбирает данные только выбранного файла (по File_ID)
  и отбрасывает поля, добавленные при записи в БД;
- файл KH7700 собирается в .dbf, TTS-100 - в .mdt, W2200 - в .mdb
  (несколько таблиц Saunders с именами исходного файла Access);
- удаление затрагивает все таблицы выбранного файла, включая files,
  saunders и MS_Files, но не трогает другой файл с тем же именем -
  привязка жесткая, по File_ID.
"""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.native_export import mdb_writer_state

MDB_WRITER_READY = mdb_writer_state()["available"]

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
-- KH7700: поля DBF (XTALROW..RR) + служебные addFilesData (Этап 19)
CREATE TABLE KH7700 (
    ID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    XTALROW TEXT,
    Temp REAL,
    FS REAL,
    FL REAL,
    R REAL,
    C0 REAL,
    C1 REAL,
    Q REAL,
    L REAL,
    RR REAL
);
-- transat: данные TTS-100 (CNA-300) + служебные поля записи
CREATE TABLE transat (
    ID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    FileName TEXT,
    FileSize INTEGER,
    File_MD5 TEXT,
    M_Type TEXT,
    Machine TEXT,
    Position INTEGER,
    T REAL,
    F REAL
);
CREATE TABLE tts100_archive (
    ID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    Position INTEGER,
    T REAL
);
-- 6 таблиц Saunders: колонки файла Access + Name/Size/Machine/MD5/M_Type/File_ID
CREATE TABLE "crystal data" (
    strCrystalID TEXT,
    File_ID INTEGER,
    fFrequencyPPM REAL,
    Name TEXT,
    Size INTEGER,
    Machine TEXT,
    MD5 TEXT,
    M_Type TEXT,
    nCount INTEGER,
    bFlag INTEGER,
    dDate TEXT
);
CREATE TABLE "crystal data_archive" (
    strCrystalID TEXT,
    File_ID INTEGER,
    fFrequencyPPM REAL
);
CREATE TABLE configuration (
    Param TEXT,
    Value REAL,
    File_ID INTEGER
);
CREATE TABLE "post process data" (
    ppName TEXT,
    ppValue REAL,
    File_ID INTEGER
);
CREATE TABLE "setup data" (
    sdName TEXT,
    sdValue REAL,
    File_ID INTEGER
);
CREATE TABLE "setup file headers" (
    sfhName TEXT,
    File_ID INTEGER
);
CREATE TABLE "temperature table" (
    tPoint REAL,
    File_ID INTEGER
);
CREATE TABLE tch2200_measurement_data (
    ID INTEGER PRIMARY KEY,
    msk_name TEXT,
    RunId INTEGER,
    File_ID INTEGER,
    Position INTEGER,
    TemperatureSetPoint REAL
);
CREATE TABLE MS_Files (
    FileName TEXT,
    FileSize INTEGER,
    FileType TEXT,
    File_MD5 TEXT,
    File_ID INTEGER,
    M_Type TEXT,
    Machine TEXT,
    Data BLOB
);
INSERT INTO machines VALUES
    (1, 'Установка KH-1', 'Measure', '192.168.1.10', 'KH7700', 'SN001', 'A', 365, '2026-06-01'),
    (2, 'Установка TTS-1', 'Measure', '192.168.1.20', 'TTS-100', 'SN002', 'B', 120, '2026-03-01'),
    (3, 'Установка W2200-1', 'Measure', '192.168.1.30', 'W2200', 'SN003', 'C', NULL, NULL),
    (4, 'Стенд ТЧХ', 'Measure', '192.168.1.12', 'ТЧХ2200', 'SN004', 'D', NULL, NULL);
-- 201 и 202 - одинаковые имена файлов у разных установок (проверка
-- жесткой привязки удаления к File_ID)
INSERT INTO saunders VALUES
    (201, 'A100.db', '2026-02-10', '192.168.1.10', 0),
    (202, 'A100.db', '2026-02-11', '192.168.1.20', 0),
    (203, 'W300.mdb', '2026-02-12', '192.168.1.30', 0),
    (204, 'MSK_204.db', '2026-02-13', '192.168.1.12', 0);
INSERT INTO files VALUES
    (201, 'A100.db', 1, 0, 1234),
    (202, 'A100.db', 2, 0, 2234),
    (203, 'W300.mdb', 3, 0, 32345),
    (204, 'MSK_204.db', 4, 0, 4234);
INSERT INTO KH7700 VALUES
    (1, 201, 'R1', 25.0, 1000000.0, 999998.0, 12.5, 3.1, 0.02, 1000, 0.003, 6),
    (2, 201, 'R2', 85.0, 1000500.0, 999950.0, 13.0, 3.2, 0.02, 900, 0.003, 6),
    (3, 207, 'R1', 25.0, 500000.0, 499990.0, 5.0, 1.0, 0.01, 800, 0.002, 4);
INSERT INTO transat VALUES
    (1, 202, 'A100.db', 2234, 'md5-202', 'B', '192.168.1.20', 1, 25.5, 100.25),
    (2, 202, 'A100.db', 2234, 'md5-202', 'B', '192.168.1.20', 2, 26.5, 101.25);
INSERT INTO tts100_archive VALUES
    (1, 207, 1, 30.0);
INSERT INTO "crystal data" VALUES
    ('XL001', 203, 10.5, 'W300.mdb', 32345, '192.168.1.30', 'md5-w3', 'C', 3, 1, '2026-01-10 12:00:00'),
    ('XL002', 203, 12.5, 'W300.mdb', 32345, '192.168.1.30', 'md5-w3', 'C', 4, 0, '2026-01-11 13:30:00');
INSERT INTO "crystal data_archive" VALUES
    ('XLA', 207, 99.0);
INSERT INTO configuration VALUES
    ('Mode', 1.0, 203),
    ('Rate', 50.0, 203);
INSERT INTO "post process data" VALUES
    ('PP1', 7.5, 203);
INSERT INTO "setup data" VALUES
    ('SD1', 1.5, 203);
INSERT INTO "setup file headers" VALUES
    ('SFH1', 203);
INSERT INTO "temperature table" VALUES
    (25.0, 203),
    (85.0, 203);
INSERT INTO tch2200_measurement_data VALUES
    (1, 'MSK', 204, NULL, 1, 25.0),
    (2, 'MSK', 204, NULL, 2, 85.0),
    (3, 'MSK', 999, NULL, 1, 30.0);
INSERT INTO MS_Files VALUES
    ('A100.db', 1234, 'DBF', 'md5-201', 201, 'A', '192.168.1.10', x'0102'),
    ('A100.db', 2234, 'DBF', 'md5-202', 202, 'B', '192.168.1.20', x'0304');
"""

# Колонки исходных файлов установок (без служебных полей записи в БД)
KH7700_DBF_FIELDS = ["XTALROW", "TEMP", "FS", "FL", "R", "C0", "C1", "Q", "L", "RR"]
TRANSAT_MDT_FIELDS = ["POSITION", "T", "F"]
CRYSTAL_DATA_FIELDS = ["strCrystalID", "fFrequencyPPM", "nCount", "bFlag", "dDate"]


def _prepare_native_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def native_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    native_db = tmp_path / "measure.db"
    _prepare_native_db(native_db)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={"name": "native", "kind": "sqlite", "params": {"file_path": str(native_db)}},
        )
        assert resp.status_code == 201, resp.text
        yield {"client": client, "conn_id": resp.json()["id"], "db": native_db}
    get_settings.cache_clear()


def _read_dbf(content: bytes, suffix: str) -> dict:
    """Читает собранный .dbf/.mdt библиотекой dbf (как драйверы Этапа 19)."""
    import shutil
    import tempfile

    import dbf

    work = Path(tempfile.mkdtemp(prefix="native_test_"))
    path = work / f"table{suffix}"
    try:
        path.write_bytes(content)
        table = dbf.Table(str(path), codepage="cp1251")
        table.open(mode=dbf.READ_ONLY)
        try:
            fields = [str(name) for name in table.field_names]
            rows = []
            for rec in table:
                if dbf.is_deleted(rec):
                    continue
                # строки C(n) в DBF паддятся пробелами до ширины поля -
                # драйверы Main читают их с rstrip (driver_write)
                rows.append(
                    {
                        name: value.rstrip() if isinstance(value, str) else value
                        for name, value in ((f, rec[f]) for f in fields)
                    }
                )
        finally:
            table.close()
        return {"fields": fields, "rows": rows}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _sqlite_count(db_path: Path, sql: str, params: tuple = ()) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()


def _sqlite_rows(db_path: Path, sql: str, params: tuple = ()) -> list:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# -------------------------------------------------------------Экспорт KH7700


def test_native_export_kh7700_dbf(native_env: dict) -> None:
    client, conn_id = native_env["client"], native_env["conn_id"]
    resp = client.post(f"/api/measure-files/{conn_id}/files/201/export-native")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/x-dbf"
    assert 'filename="A100.dbf"' in resp.headers["content-disposition"]
    assert "filename*=UTF-8''A100.dbf" in resp.headers["content-disposition"]

    data = _read_dbf(resp.content, ".dbf")
    # служебные поля записи (ID, File_ID, FileName, FileSize, File_MD5,
    # M_Type, Machine) не попадают в файл установки
    assert data["fields"] == KH7700_DBF_FIELDS
    assert len(data["rows"]) == 2
    assert data["rows"][0]["XTALROW"] == "R1"
    assert float(data["rows"][0]["TEMP"]) == 25.0
    assert data["rows"][1]["XTALROW"] == "R2"


# -------------------------------------------------------------Экспорт TTS-100


def test_native_export_tts100_mdt_same_name_other_file(native_env: dict) -> None:
    """Файл 202 (TTS-100) имеет то же имя, что 201 (KH7700): экспорт
    выбирает данные только выбранного файла - по File_ID."""
    client, conn_id = native_env["client"], native_env["conn_id"]
    resp = client.post(f"/api/measure-files/{conn_id}/files/202/export-native")
    assert resp.status_code == 200, resp.text
    assert 'filename="A100.mdt"' in resp.headers["content-disposition"]

    data = _read_dbf(resp.content, ".mdt")
    assert data["fields"] == TRANSAT_MDT_FIELDS
    assert len(data["rows"]) == 2
    assert float(data["rows"][0]["T"]) == 25.5
    assert int(data["rows"][1]["POSITION"]) == 2


# --------------------------------------------------------------Экспорт W2200


@pytest.mark.skipif(not MDB_WRITER_READY, reason="нужны java и tools/mdb-writer")
def test_native_export_w2200_mdb(native_env: dict) -> None:
    """W2200: файл .mdb из нескольких таблиц Saunders с именами как в
    исходном Access (Crystal Data, Configuration, ...)."""
    from app.db.adapters.base import ConnectionConfig
    from app.db.adapters.mdb_adapter import MdbAdapter

    client, conn_id = native_env["client"], native_env["conn_id"]
    resp = client.post(f"/api/measure-files/{conn_id}/files/203/export-native")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/x-msaccess"
    assert 'filename="W300.mdb"' in resp.headers["content-disposition"]

    export_path = native_env["db"].parent / "w300_export.mdb"
    export_path.write_bytes(resp.content)
    adapter = MdbAdapter(
        ConnectionConfig(
            kind="mdb",
            file_path=str(export_path),
            params={"file_path": str(export_path), "mdb_backend": "python"},
        )
    )
    adapter.connect()
    try:
        tables = {item.name for item in adapter.list_tables()}
        assert "Crystal Data" in tables
        assert "Configuration" in tables
        assert "Temperature Table" in tables
        # служебных таблиц файлов (files/saunders/machines) в файле нет
        assert not {"files", "saunders", "machines"} & tables

        columns = [column.name for column in adapter.list_columns("Crystal Data")]
        assert columns == CRYSTAL_DATA_FIELDS
        result = adapter.select('SELECT * FROM "Crystal Data"')
        assert len(result.rows) == 2
        first = result.rows[0]
        assert first[0] == "XL001"
        assert float(first[1]) == 10.5
        assert int(first[2]) == 3
        assert int(first[3]) == 1

        config = adapter.select('SELECT * FROM "Configuration"')
        assert len(config.rows) == 2
        assert [row[0] for row in config.rows] == ["Mode", "Rate"]

        temperature = adapter.select('SELECT * FROM "Temperature Table"')
        assert len(temperature.rows) == 2
    finally:
        adapter.close()


def test_native_export_unsupported_type(native_env: dict) -> None:
    """ТЧХ2200 не имеет формата файла установки: понятная ошибка 400."""
    client, conn_id = native_env["client"], native_env["conn_id"]
    resp = client.post(f"/api/measure-files/{conn_id}/files/204/export-native")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "native_export_unsupported_type"


def test_native_export_missing_file(native_env: dict) -> None:
    client, conn_id = native_env["client"], native_env["conn_id"]
    resp = client.post(f"/api/measure-files/{conn_id}/files/99999/export-native")
    assert resp.status_code == 404


# ----------------------------------------------------------------Удаление


def test_delete_kh7700_file_removes_all_data(native_env: dict) -> None:
    """Удаление файла 201: строки KH7700, копия MS_Files, files и saunders;
    строки другого файла (207) не задеты."""
    client, conn_id = native_env["client"], native_env["conn_id"]
    db = native_env["db"]

    resp = client.delete(f"/api/measure-files/{conn_id}/files/201")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["file_id"] == 201
    assert body["filename"] == "A100.db"
    assert body["machine_type"] == "KH7700"
    assert body["data_tables"] == [{"table": "KH7700", "deleted": 2}]
    assert body["ms_files_deleted"] == 1
    assert body["files_deleted"] == 1
    assert body["saunders_deleted"] == 1
    assert body["total_deleted"] == 5

    assert _sqlite_count(db, "SELECT COUNT(*) FROM KH7700 WHERE File_ID = 201") == 0
    assert _sqlite_count(db, "SELECT COUNT(*) FROM KH7700 WHERE File_ID = 207") == 1
    assert _sqlite_count(db, "SELECT COUNT(*) FROM MS_Files WHERE File_ID = 201") == 0
    assert _sqlite_count(db, "SELECT COUNT(*) FROM MS_Files WHERE File_ID = 202") == 1
    assert _sqlite_count(db, "SELECT COUNT(*) FROM files WHERE ID = 201") == 0
    assert _sqlite_count(db, "SELECT COUNT(*) FROM saunders WHERE File_ID = 201") == 0
    assert _sqlite_count(db, "SELECT COUNT(*) FROM saunders WHERE File_ID = 202") == 1

    # файл исчез из журнала
    listing = client.get(f"/api/measure-files/{conn_id}/files").json()
    assert 201 not in [item["file_id"] for item in listing["items"]]


def test_delete_hard_binding_same_filename(native_env: dict) -> None:
    """202 и 201 называются одинаково: удаление 202 не трогает данные 201
    и другие таблицы - привязка только по File_ID."""
    client, conn_id = native_env["client"], native_env["conn_id"]
    db = native_env["db"]

    resp = client.delete(f"/api/measure-files/{conn_id}/files/202")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    deleted_tables = {item["table"]: item["deleted"] for item in body["data_tables"]}
    assert deleted_tables == {"transat": 2}
    assert body["machine_type"] == "TTS-100"

    # файл 201 с тем же именем остался цел
    assert _sqlite_count(db, "SELECT COUNT(*) FROM KH7700 WHERE File_ID = 201") == 2
    assert _sqlite_count(db, "SELECT COUNT(*) FROM saunders WHERE File_ID = 201") == 1
    assert _sqlite_count(db, "SELECT COUNT(*) FROM transat WHERE File_ID = 202") == 0
    assert _sqlite_count(db, "SELECT COUNT(*) FROM MS_Files WHERE File_ID = 201") == 1
    # строки другого файла в архивной таблице не задеты
    assert _sqlite_count(db, "SELECT COUNT(*) FROM tts100_archive WHERE File_ID = 207") == 1


def test_delete_w2200_clears_all_saunders_tables(native_env: dict) -> None:
    """W2200: удаляются строки во всех таблицах Saunders, files и saunders."""
    client, conn_id = native_env["client"], native_env["conn_id"]
    db = native_env["db"]

    resp = client.delete(f"/api/measure-files/{conn_id}/files/203")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    deleted_tables = {item["table"]: item["deleted"] for item in body["data_tables"]}
    assert deleted_tables["crystal data"] == 2
    assert deleted_tables["configuration"] == 2
    assert deleted_tables["post process data"] == 1
    assert deleted_tables["setup data"] == 1
    assert deleted_tables["setup file headers"] == 1
    assert deleted_tables["temperature table"] == 2
    assert body["files_deleted"] == 1
    assert body["saunders_deleted"] == 1

    # архив другой установки не задет
    assert _sqlite_count(db, 'SELECT COUNT(*) FROM "crystal data_archive" WHERE File_ID = 207') == 1
    assert _sqlite_count(db, 'SELECT COUNT(*) FROM "crystal data" WHERE File_ID = 203') == 0


def test_delete_tch2200_by_msk_run(native_env: dict) -> None:
    """ТЧХ2200: строки выбираются по msk_name/RunId из имени файла - как
    при просмотре, так и при удалении."""
    client, conn_id = native_env["client"], native_env["conn_id"]
    db = native_env["db"]

    resp = client.delete(f"/api/measure-files/{conn_id}/files/204")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    deleted_tables = {item["table"]: item["deleted"] for item in body["data_tables"]}
    assert deleted_tables["tch2200_measurement_data"] == 2

    assert (
        _sqlite_count(
            db,
            "SELECT COUNT(*) FROM tch2200_measurement_data WHERE msk_name = 'MSK' AND RunId = 204",
        )
        == 0
    )
    # строки другого RunId не задеты
    assert (
        _sqlite_count(
            db,
            "SELECT COUNT(*) FROM tch2200_measurement_data WHERE RunId = 999",
        )
        == 1
    )


def test_delete_missing_file_404(native_env: dict) -> None:
    client, conn_id = native_env["client"], native_env["conn_id"]
    resp = client.delete(f"/api/measure-files/{conn_id}/files/99999")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "measure_files_file_not_found"


def test_delete_read_only_connection(native_env: dict) -> None:
    """Подключение только для чтения не дает удалять данные файла."""
    client = native_env["client"]
    created = client.post(
        "/api/connections",
        json={
            "name": "native-ro",
            "kind": "sqlite",
            "params": {"file_path": str(native_env["db"])},
            "read_only": True,
        },
    )
    assert created.status_code == 201, created.text
    ro_id = created.json()["id"]
    resp = client.delete(f"/api/measure-files/{ro_id}/files/201")
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "read_only_violation"
