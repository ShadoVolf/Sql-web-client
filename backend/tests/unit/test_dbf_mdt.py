"""Юнит-тесты поддержки файлов .mdt (аналог dBase IV) в DBF-адаптере и API файлов."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import dbf
import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.adapters.base import ConnectionConfig
from app.db.adapters.dbf_adapter import DBF_FILE_EXTENSIONS, DbfAdapter


def _make_mdt(path: Path, encoding: str = "cp866") -> None:
    """Создает .mdt файл (структура dBase III/IV) с парой записей."""
    table = dbf.Table(
        str(path),
        "NAME C(25); AGE N(3,0); BIRTH D; SCORE N(8,2)",
        codepage=encoding,
    )
    table.open(mode=dbf.READ_WRITE)
    try:
        table.append(("Иванов", 30, dbf.Date(2025, 1, 15), 12.5))
        table.append(("Петров", 41, dbf.Date(1990, 6, 1), 7.25))
    finally:
        table.close()


def test_mdt_extension_in_supported_list() -> None:
    assert ".mdt" in DBF_FILE_EXTENSIONS
    assert ".dbf" in DBF_FILE_EXTENSIONS


def test_mdt_single_file_mode(tmp_path: Path) -> None:
    _make_mdt(tmp_path / "010211-1a4.MDT")
    adapter = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=str(tmp_path / "010211-1a4.MDT"),
            params={"folder_path": str(tmp_path / "010211-1a4.MDT"), "encoding": "cp866"},
        )
    )
    adapter.connect()
    try:
        tables = adapter.list_tables()
        assert [t.name for t in tables] == ["010211-1a4"]
        columns = adapter.list_columns("010211-1a4")
        assert [c.name for c in columns] == ["NAME", "AGE", "BIRTH", "SCORE"]

        res = adapter.select('SELECT NAME, AGE FROM "010211-1a4" ORDER BY AGE DESC')
        assert res.rows == [["Петров", 41], ["Иванов", 30]]

        direct = adapter.read_records("010211-1a4")
        assert direct.row_count == 2
    finally:
        adapter.close()


def test_mdt_and_dbf_in_same_folder(tmp_path: Path) -> None:
    _make_mdt(tmp_path / "measure.mdt")
    _make_mdt(tmp_path / "people.dbf")
    adapter = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=str(tmp_path),
            params={"folder_path": str(tmp_path), "encoding": "cp866"},
        )
    )
    adapter.connect()
    try:
        names = {t.name for t in adapter.list_tables()}
        assert names == {"measure", "people"}
        files = {p.name for p in adapter.list_source_files()}
        assert files == {"measure.mdt", "people.dbf"}
        # имя таблицы = имя файла без расширения (запрос по stem)
        res = adapter.select('SELECT COUNT(*) FROM "measure"')
        assert res.rows == [[2]]
        # и по имени с расширением через resolve (прямое чтение записей)
        assert adapter.read_records("measure.mdt").row_count == 2
    finally:
        adapter.close()


def test_mdt_insert_update_delete(tmp_path: Path) -> None:
    _make_mdt(tmp_path / "t.mdt")
    adapter = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=str(tmp_path),
            params={"folder_path": str(tmp_path), "encoding": "cp866"},
        )
    )
    adapter.connect()
    try:
        adapter.execute('INSERT INTO "t" (NAME, AGE) VALUES (?, ?)', ("Сидоров", 25))
        res = adapter.select('SELECT COUNT(*) FROM "t"')
        assert res.rows == [[3]]

        adapter.execute('UPDATE "t" SET AGE = ? WHERE NAME = ?', (26, "Сидоров"))
        res = adapter.select('SELECT AGE FROM "t" WHERE NAME = ?', ("Сидоров",))
        assert res.rows == [[26]]

        adapter.execute('DELETE FROM "t" WHERE NAME = ?', ("Сидоров",))
        res = adapter.select('SELECT COUNT(*) FROM "t"')
        assert res.rows == [[2]]
    finally:
        adapter.close()


# ---------- Этап 15: доступ к таблице MDT из грида и псевдо-база "dbf" ----------


def test_mdt_read_table_with_pseudo_database(tmp_path: Path) -> None:
    """Регрессия Этапа 15: «Ошибка чтения DBF: no such table: dbf.010211-1a4».

    Дерево источников показывает единственную базу "dbf" (list_databases),
    и грид читает таблицу с database="dbf": квалификатор не должен попадать
    в SQL зеркала (010211-1a4.MDT, 2209253).
    """
    from app.services.tables import read_table

    _make_mdt(tmp_path / "010211-1a4.MDT")
    adapter = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=str(tmp_path / "010211-1a4.MDT"),
            params={"folder_path": str(tmp_path / "010211-1a4.MDT"), "encoding": "cp866"},
        )
    )
    adapter.connect()
    try:
        assert adapter.list_databases() == ["dbf"]
        page = read_table(
            adapter,
            kind="dbf",
            table="010211-1a4",
            database="dbf",
            page=1,
            page_size=50,
        )
        assert page.total == 2
        assert {row["NAME"] for row in page.rows} == {"Иванов", "Петров"}

        # вторая страница пуста, общее количество не «двигается»
        page2 = read_table(
            adapter,
            kind="dbf",
            table="010211-1a4",
            database="dbf",
            page=2,
            page_size=50,
        )
        assert page2.rows == []
        assert page2.total == 2
    finally:
        adapter.close()


def test_mdt_select_accepts_dbf_pseudo_schema(tmp_path: Path) -> None:
    """SQL оператора может ссылаться на таблицы через псевдо-базу "dbf"."""
    _make_mdt(tmp_path / "010211-1a4.MDT")
    adapter = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=str(tmp_path / "010211-1a4.MDT"),
            params={"folder_path": str(tmp_path / "010211-1a4.MDT"), "encoding": "cp866"},
        )
    )
    adapter.connect()
    try:
        for sql in (
            'SELECT COUNT(*) FROM "010211-1a4"',
            'SELECT COUNT(*) FROM "dbf"."010211-1a4"',
            'SELECT COUNT(*) FROM dbf."010211-1a4"',
            'SELECT COUNT(*) FROM DBF."010211-1a4"',
            'SELECT COUNT(*) FROM dbf."010211-1a4" WHERE dbf.NAME LIKE ?',
        ):
            res = adapter.select(sql, ["%"]) if "?" in sql else adapter.select(sql)
            assert res.rows == [[2]], sql
    finally:
        adapter.close()


def test_strip_dbf_pseudo_schema_rules() -> None:
    """Перезапись dbf.<имя> не трогает литералы и чужие идентификаторы."""
    from app.db.adapters.dbf_adapter import strip_dbf_pseudo_schema

    assert strip_dbf_pseudo_schema('SELECT * FROM dbf."010211-1a4"') == 'SELECT * FROM "010211-1a4"'
    assert (
        strip_dbf_pseudo_schema('SELECT * FROM "dbf"."010211-1a4"') == 'SELECT * FROM "010211-1a4"'
    )
    assert strip_dbf_pseudo_schema("SELECT * FROM dbf.measure") == 'SELECT * FROM "measure"'
    # расширение .mdt/.dbf - файловая запись, как в _resolve_dbf_file
    assert strip_dbf_pseudo_schema("SELECT * FROM dbf.measure.mdt") == 'SELECT * FROM "measure"'
    # строковые литералы и чужие идентификаторы не меняются
    literal = "SELECT 'текст dbf.x внутри' FROM \"t\""
    assert strip_dbf_pseudo_schema(literal) == literal
    assert strip_dbf_pseudo_schema("SELECT * FROM mydbf.col") == "SELECT * FROM mydbf.col"
    assert strip_dbf_pseudo_schema("SELECT dbf.measure - 1") == 'SELECT "measure" - 1'
    assert strip_dbf_pseudo_schema("SELECT 1") == "SELECT 1"


# ---------- API файлов: обозреватель и загрузка ----------


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("MDB_MAX_UPLOAD_MB", "10")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as tc:
        yield tc, tmp_path


def test_browse_filesystem_folders(client, tmp_path: Path) -> None:
    tc, base = client
    subdir = base / "data"
    subdir.mkdir(exist_ok=True)

    resp = tc.get("/api/files/browse", params={"path": str(base), "mode": "folders"})
    assert resp.status_code == 200
    data = resp.json()
    names = {e["name"]: e for e in data["entries"]}
    assert "data" in names and names["data"]["is_dir"]
    # в режиме folders файлы не показываются
    (base / "t.dbf").write_bytes(b"x")
    resp2 = tc.get("/api/files/browse", params={"path": str(base), "mode": "folders"})
    names2 = {e["name"] for e in resp2.json()["entries"]}
    assert "t.dbf" not in names2


def test_browse_filesystem_dbf_files_mode(client, tmp_path: Path) -> None:
    tc, base = client
    (base / "measure.mdt").write_bytes(b"\x03" + b"\x00" * 31)
    (base / "skip.txt").write_text("hello")
    resp = tc.get("/api/files/browse", params={"path": str(base), "mode": "dbf_files"})
    assert resp.status_code == 200
    names = {e["name"] for e in resp.json()["entries"]}
    assert names == {"measure.mdt"}  # .txt отфильтрован


def test_browse_filesystem_sqlite_files_mode(client, tmp_path: Path) -> None:
    """Этап 22: режим sqlite_files показывает файлы БД SQLite и папки."""
    tc, base = client
    (base / "main.db").write_bytes(b"")
    (base / "archive.sqlite3").write_bytes(b"")
    (base / "skip.txt").write_text("hello")
    (base / "sub").mkdir()
    resp = tc.get("/api/files/browse", params={"path": str(base), "mode": "sqlite_files"})
    assert resp.status_code == 200
    data = resp.json()
    names = {e["name"]: e for e in data["entries"]}
    # .db/.sqlite3 показываются, .txt отфильтрован, папки - тоже
    assert "main.db" in names and names["main.db"]["is_dir"] is False
    assert "archive.sqlite3" in names
    assert "skip.txt" not in names
    assert "sub" in names and names["sub"]["is_dir"] is True
    assert names["main.db"]["size"] == 0


def test_browse_roots(client) -> None:
    tc, _ = client
    resp = tc.get("/api/files/browse")
    assert resp.status_code == 200
    data = resp.json()
    assert data["path"] == ""
    assert len(data["roots"]) >= 1


def test_browse_missing_path(client) -> None:
    tc, _ = client
    resp = tc.get("/api/files/browse", params={"path": "/nonexistent-path-xyz"})
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "browse_path_not_found"


def test_dbf_mdt_upload(client, tmp_path: Path) -> None:
    tc, base = client
    upload_file = base / "010211-1a4.MDT"
    _make_mdt(upload_file)
    with upload_file.open("rb") as fh:
        resp = tc.post(
            "/api/files/dbf/upload",
            files={"file": ("010211-1a4.MDT", fh, "application/octet-stream")},
            data={"name": "Измерения", "encoding": "cp866", "read_only": "True"},
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["connection_id"] > 0
    assert data["filename"] == "010211-1a4.MDT"

    # загруженный файл подключается как одиночная таблица и читается
    adapter = DbfAdapter(
        ConnectionConfig(
            kind="dbf",
            file_path=data["file_path"],
            params={"folder_path": data["file_path"], "encoding": "cp866"},
        )
    )
    adapter.connect()
    try:
        # имя сохраненного файла получает уникальный суффикс, stem - имя таблицы
        table_name = Path(data["file_path"]).stem
        assert table_name.startswith("010211-1a4")
        assert [t.name for t in adapter.list_tables()] == [table_name]
        assert adapter.read_records(table_name).row_count == 2
    finally:
        adapter.close()


def test_dbf_upload_rejects_other_extensions(client) -> None:
    tc, _ = client
    resp = tc.post(
        "/api/files/dbf/upload",
        files={"file": ("table.txt", BytesIO(b"hello"), "text/plain")},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_file_extension"


def test_inspect_folder_returns_real_file_names(client, tmp_path: Path) -> None:
    tc, base = client
    _make_mdt(tmp_path / "measure.mdt")
    resp = tc.get(
        "/api/files/dbf/inspect",
        params={"folder_path": str(tmp_path), "encoding": "cp866"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["supported_extensions"] == [".dbf", ".mdt"]
    assert data["tables"][0]["file"] == "measure.mdt"


def test_inspect_accepts_single_mdt_file(client, tmp_path: Path) -> None:
    tc, base = client
    _make_mdt(tmp_path / "single.MDT")
    resp = tc.get(
        "/api/files/dbf/inspect",
        params={"folder_path": str(tmp_path / "single.MDT"), "encoding": "cp866"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["tables"][0]["name"] == "single"


def test_save_dbf_upload_empty_stream() -> None:
    from app.services.dbf_upload import save_dbf_upload

    with pytest.raises(AppError):
        save_dbf_upload(filename="empty.mdt", stream=BytesIO(b""), content_length=0)


# ---------- Этап 15: автоимя подключения по файлу и числовой индекс ----------


@pytest.fixture()
def isolated_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Клиент API со служебной БД в tmp_path (не в data/ репозитория)."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("MDB_MAX_UPLOAD_MB", "10")
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as tc:
        yield tc, tmp_path


def _upload_mdt(tc, path: Path, name: str | None, encoding: str = "cp866"):
    with path.open("rb") as fh:
        data = {"encoding": encoding, "read_only": "True"}
        if name is not None:
            data["name"] = name
        resp = tc.post(
            "/api/files/dbf/upload",
            files={"file": (path.name, fh, "application/octet-stream")},
            data=data,
        )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_mdt_upload_name_numeric_index(isolated_client, tmp_path: Path) -> None:
    """Повторная загрузка с тем же именем получает числовой индекс, не uuid."""
    tc, base = isolated_client
    upload_file = base / "010211-1a4.MDT"
    _make_mdt(upload_file)

    first = _upload_mdt(tc, upload_file, "Измерения")
    assert first["connection_name"] == "Измерения"

    second = _upload_mdt(tc, upload_file, "Измерения")
    assert second["connection_name"] == "Измерения (2)"

    third = _upload_mdt(tc, upload_file, "Измерения")
    assert third["connection_name"] == "Измерения (3)"

    # без имени - по имени файла
    fourth = _upload_mdt(tc, upload_file, None)
    assert fourth["connection_name"] == "010211-1a4"


def test_mdt_connection_auto_name_and_index(isolated_client, tmp_path: Path) -> None:
    """POST /api/connections: пустое имя для dbf берется из файла, дубликат - индекс."""
    tc, base = isolated_client
    mdt = base / "010211-1a4.MDT"
    _make_mdt(mdt)

    def create(name: str):
        resp = tc.post(
            "/api/connections",
            json={
                "name": name,
                "kind": "dbf",
                "params": {"folder_path": str(mdt), "encoding": "cp866"},
            },
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    # пустое имя - автоматически по имени файла (поле оператора исправимо)
    assert create("")["name"] == "010211-1a4"
    # повтор с пустым именом - числовой индекс
    assert create("")["name"] == "010211-1a4 (2)"
    # явное имя сохраняется, дубликат - следующий свободный индекс
    assert create("Измерения")["name"] == "Измерения"
    assert create("Измерения")["name"] == "Измерения (2)"

    names = [c["name"] for c in tc.get("/api/connections").json()]
    assert names == [
        "010211-1a4",
        "010211-1a4 (2)",
        "Измерения",
        "Измерения (2)",
    ]


def test_connection_name_case_insensitive_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """unique_connection_name не различает регистр при поиске дубликата."""
    from app.core.security import generate_fernet_key
    from app.db.init_db import init_db
    from app.services.connections import create_connection, unique_connection_name

    db_path = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("FERNET_KEY", generate_fernet_key())
    get_settings.cache_clear()
    init_db()
    try:
        create_connection(
            name="Measure",
            kind="dbf",
            params={"folder_path": str(tmp_path / "measure.mdt")},
            db_path=db_path,
        )
        # другой регистр считается дубликатом - индекс, а не ошибка UNIQUE
        assert unique_connection_name("measure", db_path=db_path) == "measure (2)"
        assert unique_connection_name("новое", db_path=db_path) == "новое"
        created = create_connection(
            name="MEASURE",
            kind="dbf",
            params={"folder_path": str(tmp_path / "measure2.mdt")},
            db_path=db_path,
        )
        assert created.name == "MEASURE (2)"
    finally:
        get_settings.cache_clear()


def test_connection_name_empty_for_other_kind_still_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Пустое имя подключения недопустимо для всех видов, кроме dbf."""
    from app.core.security import generate_fernet_key
    from app.db.init_db import init_db
    from app.services.connections import create_connection

    db_path = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("FERNET_KEY", generate_fernet_key())
    get_settings.cache_clear()
    init_db()
    try:
        with pytest.raises(AppError) as exc_info:
            create_connection(
                name="  ",
                kind="sqlite",
                params={"file_path": str(tmp_path / "x.db")},
                db_path=db_path,
            )
        assert exc_info.value.code == "invalid_connection_name"
    finally:
        get_settings.cache_clear()
