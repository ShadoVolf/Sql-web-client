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
