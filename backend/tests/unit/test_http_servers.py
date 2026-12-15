"""Тесты серверов приложений HTTP: настройки, список файлов, скачивание
zip-архивов, распаковка, подключение источников и проверка наличия файла
в выбранной БД (задача 17); ссылки на zip-архивы вида
<base_url>/Archive/<установка>/<имя-до-точки>.zip и папка установки из
machines по числовому Machine - как CompressFile/GetMachineByID в Main
(задача 22)."""

from __future__ import annotations

import sqlite3
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.models.http_servers import HttpFileItem
from app.services.http_servers import (
    _load_machine_names,
    _machine_folder,
    build_download_url,
)


# --------------------------------------------------------------------------
# Вспомогательные: тестовая БД с таблицей files/saunders и локальный HTTP-сервер
# --------------------------------------------------------------------------


def _prepare_measure_db(path: Path) -> None:
    """База с таблицей файлов по образцу ArchiveFiles.jsp (Main)."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE files (
                ID      INTEGER PRIMARY KEY,
                Name    TEXT NOT NULL,
                dater   TEXT,
                Size    INTEGER,
                Machine TEXT,
                Path    TEXT,
                Archive INTEGER DEFAULT 0
            );
            CREATE TABLE saunders (
                File_ID  TEXT,
                FileName TEXT,
                Date     TEXT,
                Machine  TEXT,
                Archive  INTEGER DEFAULT 0
            );
            INSERT INTO files (ID, Name, dater, Size, Machine, Path, Archive)
                VALUES
                (112226, 'msk_name_1001.db', '2024-05-01 10:00:00', 20480, 'W2200-1', 'Archives/2024/05', 0),
                (112225, 'msk_name_1000.db', '2024-04-28 09:30:00', 10240, 'W2200-1', 'Archives/2024/04', 1),
                (112224, 'old_file.db',      '2024-04-01 08:00:00', 512,   'TTS-100', 'Archives/2024/04', 0);
            INSERT INTO saunders (File_ID, FileName, Date, Machine, Archive)
                VALUES
                ('112226', 'msk_name_1001.db', '2024-05-01 10:00:00', '192.168.1.50', 0),
                ('112225', 'msk_name_1000.db', '2024-04-28 09:30:00', '192.168.1.50', 1);
            """
        )
        conn.commit()
    finally:
        conn.close()


def _prepare_measure_db_numeric(path: Path) -> None:
    """База, где Machine и dater - числа (как MSSQL: Machine INTEGER = 8).

    Регрессия задачи 21: раньше числовая Установка ломала список файлов
    ошибкой pydantic string_type (int вместо str).
    """
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE files (
                ID      INTEGER PRIMARY KEY,
                Name    TEXT NOT NULL,
                dater   INTEGER,
                Size    INTEGER,
                Machine INTEGER,
                Path    TEXT,
                Archive INTEGER DEFAULT 0
            );
            INSERT INTO files (ID, Name, dater, Size, Machine, Path, Archive)
                VALUES
                (112226, 'msk_name_1001.db', 20240501, 20480, 8, 'Archives/2024/05', 0),
                (112225, 'msk_name_1000.db', 20240428, 10240, 8, 'Archives/2024/04', 1),
                (112224, 'old_file.db',      NULL,     512,   NULL, 'Archives/2024/04', 0);
            """
        )
        conn.commit()
    finally:
        conn.close()


def _prepare_main_files_db(path: Path) -> None:
    """База как в Main: files без Path, Machine - число, есть machines.

    Files.WriteToDBSyncFiles пишет в files исходное имя (151226ch2.mdb)
    и Machine_Type (число, напр. 8), колонки Path в таблице нет - папку
    архива дает GetMachineByID по таблице machines (8 -> Saunders2),
    а на сервере приложений лежит /Archive/Saunders2/151226ch2.zip
    (CompressFile.addMask упаковывает по маске Files.getMask).
    """
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE files (
                ID      INTEGER PRIMARY KEY,
                Name    TEXT NOT NULL,
                dater   TEXT,
                Size    INTEGER,
                Machine INTEGER
            );
            CREATE TABLE machines (
                ID   INTEGER PRIMARY KEY,
                Name TEXT NOT NULL
            );
            INSERT INTO files (ID, Name, dater, Size, Machine)
                VALUES
                (151226, '151226ch2.mdb', '15.12.26 08:31:40', 10240, 8),
                (151225, '261225_L.mdb',   '26.12.25 21:05:00', 20480, 9);
            INSERT INTO machines (ID, Name)
                VALUES (8, 'Saunders2'), (9, 'Saunders1');
            """
        )
        conn.commit()
    finally:
        conn.close()


class _ArchiveHandler(BaseHTTPRequestHandler):
    """Раздает заранее подготовленные файлы из каталога (метод GET)."""

    serve_root: Path = Path("/nonexistent")

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        # путь приходит закодированным; сегменты /Archives/2024/05/<имя>
        from urllib.parse import unquote

        relative = unquote(self.path.lstrip("/"))
        candidate = (self.serve_root / relative).resolve()
        try:
            candidate.relative_to(self.serve_root.resolve())
        except ValueError:
            self.send_error(403)
            return
        if not candidate.is_file():
            self.send_error(404)
            return
        payload = candidate.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # тишина в выводе тестов
        return


@pytest.fixture()
def archive_server(tmp_path: Path):
    """Локальный HTTP-сервер приложений, раздающий файлы из tmp_path."""
    _ArchiveHandler.serve_root = tmp_path
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ArchiveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _make_zip(path: Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)


def _sqlite_bytes() -> bytes:
    """Байты минимальной рабочей БД SQLite (файл во временном каталоге)."""
    tmp = Path("/tmp/_http_servers_sample.db")
    conn = sqlite3.connect(tmp)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS sample (id INTEGER PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO sample (value) VALUES ('measurement')")
        conn.commit()
    finally:
        conn.close()
    payload = tmp.read_bytes()
    tmp.unlink(missing_ok=True)
    return payload


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Приложение со служебной БД и каталогом загрузок во временном каталоге."""
    service_db = tmp_path / "service.db"
    downloads_dir = tmp_path / "downloads"
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("DOWNLOADS_DIR", str(downloads_dir))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    from app.main import create_app

    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


# --------------------------------------------------------------------------
# CRUD серверов приложений
# --------------------------------------------------------------------------


def test_http_servers_crud(client: TestClient) -> None:
    # создание с некорректным адресом отклоняется
    bad = client.post(
        "/api/http-servers",
        json={"name": "НПК-2", "base_url": "ftp://192.168.1.10/archives"},
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "invalid_http_server_url"

    created = client.post(
        "/api/http-servers",
        json={
            "name": "НПК-2 архив",
            "base_url": "http://192.168.1.10/Archives/",
            "token": "secret-token",
            "timeout_seconds": 15,
        },
    )
    assert created.status_code == 201
    server = created.json()
    server_id = server["id"]
    assert server["has_token"] is True
    assert "token" not in server  # токен не возвращается

    # дубликат имени
    duplicate = client.post(
        "/api/http-servers", json={"name": "НПК-2 архив", "base_url": "http://other/"}
    )
    assert duplicate.status_code == 409

    # список
    listing = client.get("/api/http-servers")
    assert listing.status_code == 200
    assert [item["name"] for item in listing.json()] == ["НПК-2 архив"]

    # изменение: пустой токен удаляет, отсутствие поля - не меняет
    updated = client.put(
        f"/api/http-servers/{server_id}",
        json={"base_url": "http://192.168.1.20/Archives"},
    )
    assert updated.status_code == 200
    assert updated.json()["base_url"] == "http://192.168.1.20/Archives"
    assert updated.json()["name"] == "НПК-2 архив"
    assert updated.json()["has_token"] is True

    cleared = client.put(f"/api/http-servers/{server_id}", json={"token": ""})
    assert cleared.status_code == 200
    assert cleared.json()["has_token"] is False

    # удаление и 404 после него
    deleted = client.delete(f"/api/http-servers/{server_id}")
    assert deleted.status_code == 200
    assert deleted.json()["name"] == "НПК-2 архив"
    assert client.get("/api/http-servers").json() == []
    missing = client.put(f"/api/http-servers/{server_id}", json={"name": "x"})
    assert missing.status_code == 404


def test_http_server_availability_check(client: TestClient, archive_server: str) -> None:
    # недоступный адрес (пустой порт) - соединение не установлено
    offline = client.post(
        "/api/http-servers/test",
        json={"base_url": "http://127.0.0.1:1/Archives", "timeout_seconds": 2},
    )
    assert offline.status_code == 200
    assert offline.json()["reachable"] is False
    assert offline.json()["ok"] is False

    # локальный сервер отвечает 404 на корень - это значит «доступен»
    online = client.post(
        "/api/http-servers/test", json={"base_url": archive_server, "timeout_seconds": 5}
    )
    assert online.status_code == 200
    body = online.json()
    assert body["reachable"] is True
    assert body["ok"] is True
    assert body["status"] == 404  # любой HTTP-ответ = доступность

    # проверка сохраненного сервера
    created = client.post(
        "/api/http-servers", json={"name": "локальный", "base_url": archive_server}
    )
    server_id = created.json()["id"]
    saved = client.post(f"/api/http-servers/{server_id}/test")
    assert saved.status_code == 200
    assert saved.json()["reachable"] is True


# --------------------------------------------------------------------------
# Список файлов таблицы Files выбранной БД
# --------------------------------------------------------------------------


def test_list_db_files_and_check_in_db(
    client: TestClient, archive_server: str, tmp_path: Path
) -> None:
    measure_db = tmp_path / "measure.db"
    _prepare_measure_db(measure_db)
    conn_id = client.post(
        "/api/connections",
        json={"name": "измерения", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
    ).json()["id"]
    server_id = client.post(
        "/api/http-servers", json={"name": "НПК-2", "base_url": archive_server}
    ).json()["id"]

    # список файлов: сортировка по ID по убыванию, ссылка <base>/<Path>/
    # <имя-до-точки>.zip - на сервере приложений файлы лежат в zip-архивах
    # (CompressFile.addMask: msk_name_1001.db -> msk_name_1001.zip)
    listing = client.get(
        "/api/http-servers/files",
        params={"connection_id": conn_id, "server_id": server_id, "page_size": 10},
    )
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 3
    first = body["items"][0]
    assert first["file_id"] == 112226
    assert first["name"] == "msk_name_1001.db"
    assert first["path"] == "Archives/2024/05"
    assert first["size_kb"] == 20.0
    assert first["archive"] == 0
    assert first["download_url"] == f"{archive_server}/Archives/2024/05/msk_name_1001.zip"

    # поиск по имени
    found = client.get(
        "/api/http-servers/files",
        params={"connection_id": conn_id, "server_id": server_id, "search": "msk_name_1000"},
    )
    assert found.json()["total"] == 1
    assert found.json()["items"][0]["name"] == "msk_name_1000.db"
    assert found.json()["items"][0]["archive"] == 1

    # таблица файлов не найдена
    empty_db = tmp_path / "empty.db"
    sqlite3.connect(empty_db).close()
    other_id = client.post(
        "/api/connections",
        json={"name": "пустая", "kind": "sqlite", "params": {"file_path": str(empty_db)}},
    ).json()["id"]
    missing = client.get("/api/http-servers/files", params={"connection_id": other_id})
    assert missing.status_code == 404

    # проверка наличия файла в выбранной БД: есть (saunders + files)
    exists = client.post(
        "/api/http-servers/check-file",
        json={"connection_id": conn_id, "name": "msk_name_1001.db"},
    )
    assert exists.status_code == 200
    check = exists.json()
    assert check["exists"] is True
    assert check["in_file_log"] is True
    assert check["in_file_meta"] is True
    assert check["file_log_rows"][0]["file_id"] == "112226"
    assert check["file_meta_row"]["archive"] == 0

    # файла нет в БД
    absent = client.post(
        "/api/http-servers/check-file",
        json={"connection_id": conn_id, "name": "unknown_file.db"},
    )
    assert absent.json()["exists"] is False
    assert absent.json()["in_file_log"] is False

    # поиск по File_ID
    by_id = client.post(
        "/api/http-servers/check-file",
        json={"connection_id": conn_id, "name": "", "file_id": "112225"},
    )
    assert by_id.json()["exists"] is True
    assert by_id.json()["file_log_rows"][0]["name"] == "msk_name_1000.db"


def test_list_db_files_numeric_machine_and_date(
    client: TestClient, tmp_path: Path
) -> None:
    """Задача 21: Machine/dater - числа в БД -> в ответе строки, не 500.

    Раньше падало pydantic ValidationError string_type (machine=8, int),
    воспроизводит GET /api/http-servers/files из баг-репорта.
    """
    measure_db = tmp_path / "measure_numeric.db"
    _prepare_measure_db_numeric(measure_db)
    conn_id = client.post(
        "/api/connections",
        json={"name": "измерения", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
    ).json()["id"]

    listing = client.get(
        "/api/http-servers/files",
        params={"connection_id": conn_id, "page_size": 10},
    )
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 3
    by_name = {item["name"]: item for item in body["items"]}
    # число 8 приходит строкой, NULL остается None
    assert by_name["msk_name_1001.db"]["machine"] == "8"
    assert by_name["msk_name_1001.db"]["date"] == "20240501"
    assert by_name["old_file.db"]["machine"] is None
    assert by_name["old_file.db"]["date"] is None

    # сортировка по числовой Установке (desc: числа, затем NULL) не ломается
    machine_sorted = client.get(
        "/api/http-servers/files",
        params={"connection_id": conn_id, "sort": "machine", "sort_order": "desc"},
    )
    assert machine_sorted.status_code == 200
    assert [item["machine"] for item in machine_sorted.json()["items"]] == ["8", "8", None]


def test_http_file_item_coerces_numeric_columns() -> None:
    """Схема HttpFileItem сама приводит числа к строке (machine=8, int)."""
    item = HttpFileItem(
        file_id=112226, name="msk_name_1001.db", date=20240501, machine=8, archive=0
    )
    assert item.machine == "8"
    assert item.date == "20240501"

    empty = HttpFileItem(machine=None, date=None)
    assert empty.machine is None
    assert empty.date is None

    text = HttpFileItem(machine="W2200-1", date="2024-05-01 10:00:00")
    assert text.machine == "W2200-1"
    assert text.date == "2024-05-01 10:00:00"


def test_build_download_url_like_archive_files_jsp() -> None:
    """Ссылка как в Main/ArchiveFiles.jsp: server_dyr + Path + "/" + Name.

    Main пишет Path в archive_files двойными слэшами
    («//Archive//<сервер>» в CompressFile.WriteToArchiveTable), ссылка
    нужна вида http://mes1:8080/Archive/Saunders1/261225_L.zip. Имя
    всегда приводится к .zip - файлы на сервере приложений лежат
    в zip-архивах (CompressFile.addMask, задача 22).
    """
    # Пример из задачи: base_url + Path (Main) + Name
    url = build_download_url("http://mes1:8080", "//Archive//Saunders1", "261225_L.zip")
    assert url == "http://mes1:8080/Archive/Saunders1/261225_L.zip"

    # base_url с завершающим слэшем не удваивает его
    assert (
        build_download_url("http://mes1:8080/", "//Archive//Saunders1", "261225_L.zip")
        == url
    )

    # Path с обратными слэшами (Windows-стиль) - то же звено, что и браузер
    assert (
        build_download_url("http://mes1:8080", "\\\\Archive\\\\Saunders1", "261225_L.zip")
        == url
    )
    assert (
        build_download_url("http://mes1:8080", "\\Archive\\Saunders1", "261225_L.zip")
        == url
    )

    # исходное имя (.mdb/.db) в ссылке превращается в zip-имя по маске
    # Files.getMask - имя до первой точки (CompressFile.addMask)
    assert (
        build_download_url("http://mes1:8080", "//Archive//Saunders1", "261225_L.db")
        == "http://mes1:8080/Archive/Saunders1/261225_L.zip"
    )
    # имя без расширения тоже получает .zip
    assert (
        build_download_url("http://mes1:8080", "//Archive//Saunders1", "261225_L")
        == "http://mes1:8080/Archive/Saunders1/261225_L.zip"
    )

    # пустой Path без установки - корень архива /Archive (задача 22)
    assert (
        build_download_url("http://mes1:8080", "", "261225_L.zip")
        == "http://mes1:8080/Archive/261225_L.zip"
    )

    # пробелы и кириллица кодируются (quote), слэши Path остаются разделителями
    assert (
        build_download_url("http://mes1:8080", "//Archive//Saunders 1", "москва 1001.zip")
        == "http://mes1:8080/Archive/Saunders%201/%D0%BC%D0%BE%D1%81%D0%BA%D0%B2%D0%B0%201001.zip"
    )


def test_build_download_url_archive_folder_by_machine() -> None:
    """Задача 22: без Path ссылка - <base>/Archive/<установка>/<маска>.zip.

    Пример из баг-репорта: на сервер уходило
    http://MES1:8080/151226ch2.mdb, а должно
    http://mes1:8080/Archive/Saunders2/151226ch2.zip - папку дает machine_name
    (machines по числовому Machine, как GetMachineByID) или нечисловое Machine.
    """
    expected = "http://mes1:8080/Archive/Saunders2/151226ch2.zip"

    # имя установки передано явно (из колонки machine_name списка файлов)
    assert (
        build_download_url("http://mes1:8080", "", "151226ch2.mdb", machine_name="Saunders2")
        == expected
    )
    # числовой Machine + таблица machines (8 -> Saunders2)
    assert (
        build_download_url(
            "http://mes1:8080",
            "",
            "151226ch2.mdb",
            machine="8",
            machine_names={"8": "Saunders2"},
        )
        == expected
    )
    # machine_name важнее словаря machines
    assert (
        build_download_url(
            "http://mes1:8080",
            "",
            "151226ch2.mdb",
            machine="8",
            machine_name="Saunders2",
            machine_names={"8": "Другая"},
        )
        == expected
    )
    # нечисловое Machine - само имя установки (Saunders1, W2200-1)
    assert (
        build_download_url("http://mes1:8080", "", "261225_L.mdb", machine="Saunders1")
        == "http://mes1:8080/Archive/Saunders1/261225_L.zip"
    )
    # числовой Machine без machines - только корень архива
    assert (
        build_download_url("http://mes1:8080", "", "261225_L.mdb", machine="8")
        == "http://mes1:8080/Archive/261225_L.zip"
    )
    # совсем без Machine - тоже корень архива
    assert (
        build_download_url("http://mes1:8080", "", "261225_L.mdb")
        == "http://mes1:8080/Archive/261225_L.zip"
    )
    # Path из БД важнее установки: папку берем из Path, а не из Machine
    assert (
        build_download_url(
            "http://mes1:8080",
            "//Archive//Saunders1",
            "261225_L.mdb",
            machine="8",
            machine_name="Saunders2",
        )
        == "http://mes1:8080/Archive/Saunders1/261225_L.zip"
    )


def test_machine_folder_helpers() -> None:
    """Задача 22: _machine_folder/_load_machine_names - как GetMachineByID."""
    assert _machine_folder("8", {"8": "Saunders2"}) == "Saunders2"
    assert _machine_folder("Saunders1", None) == "Saunders1"  # нечисловое - как есть
    assert _machine_folder("W2200-1", {}) == "W2200-1"
    assert _machine_folder("8", {}) == ""  # число без machines - не угадать
    assert _machine_folder("", {"8": "Saunders2"}) == ""
    assert _machine_folder(None, None) == ""
    # пробелы убираются, ключ словаря без учета регистра
    assert _machine_folder(" 8 ", {"8": "Saunders2"}) == "Saunders2"

    # _load_machine_names: без таблицы machines - пусто, не ошибка
    class _NoTables:
        def list_tables(self, database=None):  # noqa: ANN001, N802
            return []

        def list_columns(self, table, database=None):  # noqa: ANN001, N802
            raise AssertionError("не должно дойти до колонок")

        def select(self, sql, params=None):  # noqa: ANN001, ARG002, N802
            raise AssertionError("не должно дойти до select")

    assert _load_machine_names(_NoTables(), kind="sqlite") == {}


def test_download_url_in_files_listing_like_main(
    client: TestClient, archive_server: str, tmp_path: Path
) -> None:
    """GET /files: download_url для Path в стиле Main (//Archive//<сервер>).

    Воспроизводит данные Main (CompressFile -> archive_files) в таблице
    files выбранной БД: ссылка должна получиться
    <base_url>/Archive/<сервер>/<Name> без двойных слэшей.
    """
    measure_db = tmp_path / "measure_main_style.db"
    conn = sqlite3.connect(measure_db)
    try:
        conn.executescript(
            """
            CREATE TABLE files (
                ID      INTEGER PRIMARY KEY,
                Name    TEXT NOT NULL,
                dater   TEXT,
                Size    INTEGER,
                Machine TEXT,
                Path    TEXT,
                Archive INTEGER DEFAULT 0
            );
            INSERT INTO files (ID, Name, dater, Size, Machine, Path, Archive)
                VALUES (301, '261225_L.zip', '26.12.25', 10240, 'Saunders1',
                        '//Archive//Saunders1', 0);
            """
        )
        conn.commit()
    finally:
        conn.close()

    conn_id = client.post(
        "/api/connections",
        json={"name": "main-style", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
    ).json()["id"]
    server_id = client.post(
        "/api/http-servers", json={"name": "НПК-2", "base_url": archive_server}
    ).json()["id"]

    listing = client.get(
        "/api/http-servers/files",
        params={"connection_id": conn_id, "server_id": server_id},
    )
    assert listing.status_code == 200
    item = listing.json()["items"][0]
    assert item["name"] == "261225_L.zip"
    assert item["path"] == "//Archive//Saunders1"  # Path из БД не меняется
    assert item["download_url"] == f"{archive_server}/Archive/Saunders1/261225_L.zip"

    # скачивание идет по той же нормализованной ссылке
    # (архив на «сервере» лежит по пути из Path: <корень>/Archive/Saunders1/<Name>)
    zip_dir = tmp_path / "Archive" / "Saunders1"
    zip_dir.mkdir(parents=True, exist_ok=True)
    _make_zip(zip_dir / "261225_L.zip", {"261225_L.db": _sqlite_bytes()})
    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={"name": "261225_L.zip", "path": "//Archive//Saunders1", "connect": True},
    )
    assert response.status_code == 200
    assert response.json()["url"] == f"{archive_server}/Archive/Saunders1/261225_L.zip"
    assert response.json()["connections_created"] == 1


def test_list_db_files_archive_folder_from_machines(
    client: TestClient, archive_server: str, tmp_path: Path
) -> None:
    """Задача 22: files без Path + числовой Machine -> ссылка через machines.

    Как в Main: Files.WriteToDBSyncFiles пишет в files исходное имя
    (151226ch2.mdb) и числовой Machine_Type, колонки Path нет. Ссылка
    должна строиться через имя установки из machines (GetMachineByID:
    8 -> Saunders2) и zip-маску имени - как складывает файлы
    CompressFile.addMask: /Archive/Saunders2/151226ch2.zip.
    """
    measure_db = tmp_path / "main_files.db"
    _prepare_main_files_db(measure_db)
    conn_id = client.post(
        "/api/connections",
        json={"name": "main-files", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
    ).json()["id"]
    server_id = client.post(
        "/api/http-servers", json={"name": "НПК-2", "base_url": archive_server}
    ).json()["id"]

    listing = client.get(
        "/api/http-servers/files",
        params={"connection_id": conn_id, "server_id": server_id, "page_size": 10},
    )
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 2
    by_name = {item["name"]: item for item in body["items"]}

    # строка из баг-репорта: 151226ch2.mdb, Machine=8 -> Saunders2
    first = by_name["151226ch2.mdb"]
    assert first["machine"] == "8"
    assert first["machine_name"] == "Saunders2"
    assert first["path"] == ""  # колонки Path в таблице нет -> папка из machines
    assert first["download_url"] == f"{archive_server}/Archive/Saunders2/151226ch2.zip"

    second = by_name["261225_L.mdb"]
    assert second["machine_name"] == "Saunders1"
    assert second["download_url"] == f"{archive_server}/Archive/Saunders1/261225_L.zip"


def test_download_route_machine_folder(
    client: TestClient, archive_server: str, tmp_path: Path
) -> None:
    """Задача 22: POST /download строит ссылку по Machine/machine_name.

    Пример из баг-репорта: на сервер уходило http://MES1:8080/151226ch2.mdb,
    а должно http://mes1:8080/Archive/Saunders2/151226ch2.zip. Папку дает
    machine_name или machines по числовому Machine (через connection_id);
    числовой Machine без machines - корень архива /Archive. Скачанный zip
    распаковывается, исходное расширение (.mdb) - у файла внутри архива.
    """
    server_id = client.post(
        "/api/http-servers", json={"name": "НПК-2", "base_url": archive_server}
    ).json()["id"]
    # архив на «сервере приложений»: /Archive/Saunders2/151226ch2.zip
    zip_dir = tmp_path / "Archive" / "Saunders2"
    zip_dir.mkdir(parents=True, exist_ok=True)
    _make_zip(zip_dir / "151226ch2.zip", {"151226ch2.db": _sqlite_bytes()})

    # 1) machine_name из списка файлов -> папка установки
    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={"name": "151226ch2.mdb", "machine_name": "Saunders2", "connect": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["url"] == f"{archive_server}/Archive/Saunders2/151226ch2.zip"
    assert body["connections_created"] == 1
    assert body["extracted"][0]["filename"] == "151226ch2.db"  # распакован исходный файл

    # 2) числовой Machine + БД с machines (connection_id) -> папка из machines
    measure_db = tmp_path / "main_files.db"
    _prepare_main_files_db(measure_db)
    conn_id = client.post(
        "/api/connections",
        json={"name": "main-files", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
    ).json()["id"]
    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={
            "name": "151226ch2.mdb",
            "machine": "8",
            "connection_id": conn_id,
            "connect": False,
        },
    )
    assert response.status_code == 200
    assert response.json()["url"] == f"{archive_server}/Archive/Saunders2/151226ch2.zip"

    # 3) числовой Machine без machines - корень архива /Archive
    root_dir = tmp_path / "Archive"
    _make_zip(root_dir / "261225_L.zip", {"261225_L.db": _sqlite_bytes()})
    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={"name": "261225_L.mdb", "machine": "404", "connect": True},
    )
    assert response.status_code == 200
    assert response.json()["url"] == f"{archive_server}/Archive/261225_L.zip"
    assert response.json()["connections_created"] == 1


# --------------------------------------------------------------------------
# Скачивание, распаковка, подключение источников
# --------------------------------------------------------------------------


def test_download_extract_and_register(
    client: TestClient, archive_server: str, tmp_path: Path
) -> None:
    measure_db = tmp_path / "measure.db"
    _prepare_measure_db(measure_db)
    conn_id = client.post(
        "/api/connections",
        json={"name": "измерения", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
    ).json()["id"]
    server_id = client.post(
        "/api/http-servers", json={"name": "НПК-2", "base_url": archive_server}
    ).json()["id"]

    # архив на «сервере приложений»: БД SQLite + dbf + неподдерживаемый файл
    zip_path = tmp_path / "msk_name_1001.zip"
    _make_zip(
        zip_path,
        {
            "msk_name_1001.db": _sqlite_bytes(),
            "data/KH7700.dbf": b"Not a real dbf, but extension matters",
            "readme.txt": b"ignored",
        },
    )
    (tmp_path / "Archives" / "2024" / "05").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Archives" / "2024" / "05" / "msk_name_1001.zip").write_bytes(zip_path.read_bytes())

    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={
            "name": "msk_name_1001.zip",
            "path": "Archives/2024/05",
            "file_id": "112226",
            "connection_id": conn_id,
            "connect": True,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["url"] == f"{archive_server}/Archives/2024/05/msk_name_1001.zip"
    assert body["size_bytes"] > 0
    assert body["connections_created"] == 2  # sqlite + dbf
    assert body["db_check"]["exists"] is True
    assert body["db_check"]["in_file_log"] is True

    kinds = {entry["filename"]: entry for entry in body["extracted"]}
    assert kinds["msk_name_1001.db"]["kind"] == "sqlite"
    assert kinds["msk_name_1001.db"]["connection_id"] is not None
    assert kinds["KH7700.dbf"]["kind"] == "dbf"
    assert kinds["readme.txt"]["error"] is not None

    # созданные подключения читаются и работают: в sqlite-файле есть таблица
    new_conn_id = kinds["msk_name_1001.db"]["connection_id"]
    tables = client.get(f"/api/connections/{new_conn_id}/tables").json()
    assert any(t["name"] == "sample" for t in tables)

    # файл лежит в downloads_dir и удаляется вместе с подключением
    settings = get_settings()
    file_path = Path(kinds["msk_name_1001.db"]["connection_name"])  # имя не путь
    del file_path
    listing = client.get("/api/connections").json()
    stored = next(c for c in listing if c["id"] == new_conn_id)
    extracted_path = Path(str(stored["params"]["file_path"]))
    assert extracted_path.is_file()
    assert str(settings.downloads_dir.resolve()) in str(extracted_path.resolve())
    deleted = client.delete(f"/api/connections/{new_conn_id}")
    assert deleted.json()["file_deleted"] is True
    assert not extracted_path.exists()


def test_download_zip_slip_protection(client: TestClient, archive_server: str, tmp_path: Path) -> None:
    server_id = client.post(
        "/api/http-servers", json={"name": "НПК-2", "base_url": archive_server}
    ).json()["id"]
    zip_path = tmp_path / "evil.zip"
    _make_zip(zip_path, {"../evil.txt": b"boom"})
    (tmp_path / "Archives").mkdir(exist_ok=True)
    (tmp_path / "Archives" / "evil.zip").write_bytes(zip_path.read_bytes())

    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={"name": "evil.zip", "path": "Archives", "connect": True},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "zip_unsafe_path"
    assert not (tmp_path / "evil.txt").exists()


def test_download_not_a_zip(client: TestClient, archive_server: str, tmp_path: Path) -> None:
    server_id = client.post(
        "/api/http-servers", json={"name": "НПК-2", "base_url": archive_server}
    ).json()["id"]
    (tmp_path / "Archives").mkdir(exist_ok=True)
    (tmp_path / "Archives" / "plain.zip").write_bytes(b"not a zip at all")

    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={"name": "plain.zip", "path": "Archives", "connect": True},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_zip_archive"


def test_download_missing_file_on_server(client: TestClient, archive_server: str) -> None:
    server_id = client.post(
        "/api/http-servers", json={"name": "НПК-2", "base_url": archive_server}
    ).json()["id"]
    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={"name": "ghost.zip", "path": "Archives", "connect": True},
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "http_download_failed"
