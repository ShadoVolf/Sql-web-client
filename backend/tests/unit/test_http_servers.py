"""Тесты серверов приложений HTTP: настройки, список файлов, скачивание
zip-архивов, распаковка, подключение источников и проверка наличия файла
в выбранной БД (задача 17); ссылки на zip-архивы вида
<base_url>/Archive/<Dir>/<имя-до-точки>.zip, где Dir - папка архива
машины из таблицы machines (Dir не Name - как updateServerDir/
CompressFile в Main), кириллица кодируется UTF-8 percent-кодированием
(RFC 3986, Tomcat 8+; cp1251 - запасной вариант старых серверов) -
задача 22, баг-фикс 2 и 3."""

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
    _load_machine_info,
    _machine_folder,
    _quote_path_segment,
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
    и Machine_Type (число), колонки Path в таблице нет. Папку архива
    дает machines.Dir (updateServerDir -> CompressFile folderServer:
    Path = «//Archive//<Dir>»), а Name (GetMachineByID) - только подпись
    в колонке «Установка»: Name = «W2200(72739)», Dir = «W2200»,
    на сервере приложений лежит /Archive/W2200/141226-2ch1.zip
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
                Name TEXT NOT NULL,
                Dir  TEXT
            );
            INSERT INTO files (ID, Name, dater, Size, Machine)
                VALUES
                (151226, '151226ch2.mdb', '15.12.26 08:31:40', 10240, 8),
                (151225, '261225_L.mdb',   '26.12.25 21:05:00', 20480, 9),
                (141226, '141226-2ch1.mdb', '14.12.26 10:00:00', 10240, 2),
                (266548, '26-6548_послб1.mdb', '26.12.26 09:00:00', 20480, 5);
            INSERT INTO machines (ID, Name, Dir)
                VALUES
                (8, 'Saunders2', 'Saunders2'),
                (9, 'Saunders1', 'Saunders1'),
                (2, 'W2200(72739)', 'W2200'),
                (5, 'W5250(42358)', 'W5250');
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


class _LegacyCp1251Handler(_ArchiveHandler):
    """«Старый» сервер Main (страницы Windows-1251): путь декодирует cp1251."""

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        from urllib.parse import unquote

        relative = unquote(self.path.lstrip("/"), encoding="cp1251")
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

    # пробелы кодируются %20, кириллица - байтами UTF-8 (баг-фикс 3 задачи
    # 22: RFC 3986, Tomcat 8+ декодирует URI как UTF-8; cp1251-ссылку
    # сервер MES1 отвергал с ошибкой), слэши Path остаются разделителями
    assert (
        build_download_url("http://mes1:8080", "//Archive//Saunders 1", "москва 1001.zip")
        == "http://mes1:8080/Archive/Saunders%201/"
        "%D0%BC%D0%BE%D1%81%D0%BA%D0%B2%D0%B0%201001.zip"
    )
    # ASCII sub-delims (скобки и дефисы) браузер не кодирует: без %28%29
    assert (
        build_download_url("http://MES1:8080", "", "141226-2ch1.zip", machine="W2200(72739)")
        == "http://MES1:8080/Archive/W2200(72739)/141226-2ch1.zip"
    )
    # баг-фикс 3: по умолчанию UTF-8 - пример из баг-репорта (сервер MES1
    # отвечал ошибкой на cp1251-ссылку 26-6580_%EF%EE%F1%EB%E52.zip)
    assert (
        build_download_url(
            "http://MES1:8080",
            "",
            "26-6580_после2.zip",
            machine="5",
            machines={"5": {"name": "W5250(42358)", "dir": "W5250_72706"}},
        )
        == "http://MES1:8080/Archive/W5250_72706/26-6580_"
        "%D0%BF%D0%BE%D1%81%D0%BB%D0%B52.zip"
    )
    # encoding="cp1251" - запасной вариант старых серверов Main
    # (страницы charset=Windows-1251, старые браузеры)
    assert (
        build_download_url(
            "http://MES1:8080",
            "",
            "26-6548_послб1.zip",
            machine="5",
            machines={"5": {"name": "W5250(42358)", "dir": "W5250"}},
            encoding="cp1251",
        )
        == "http://MES1:8080/Archive/W5250/26-6548_"
        "%EF%EE%F1%EB%E11.zip"
    )


def test_quote_path_segment_utf8_default_and_cp1251_legacy() -> None:
    """Кодирование сегмента - UTF-8 percent-кодирование (RFC 3986).

    Баг-фикс 3 задачи 22: UTF-8-серверы (Tomcat 8+ с URIEncoding=UTF-8,
    браузеры из адресной строки) отвергают cp1251-байты
    (после -> %EF%EE%F1%EB%E5 - невалидный UTF-8, HTTP 400/404 -
    баг-репорт MES1), поэтому кириллица по умолчанию кодируется UTF-8
    (послб -> %D0%BF%D0%BE%D1%81%D0%BB%D0%B1); encoding="cp1251" -
    запасной вариант старых серверов Main (charset=Windows-1251).
    """
    # скобки/дефисы/подчеркивания остаются как есть
    assert _quote_path_segment("W2200(72739)-1_2") == "W2200(72739)-1_2"
    # кириллица - UTF-8 (по умолчанию)
    assert _quote_path_segment("26-6548_послб1") == "26-6548_%D0%BF%D0%BE%D1%81%D0%BB%D0%B11"
    assert _quote_path_segment("москва") == "%D0%BC%D0%BE%D1%81%D0%BA%D0%B2%D0%B0"
    # legacy: encoding="cp1251" - байты Windows-1251
    assert (
        _quote_path_segment("26-6548_послб1", encoding="cp1251")
        == "26-6548_%EF%EE%F1%EB%E11"
    )
    assert _quote_path_segment("москва", encoding="cp1251") == "%EC%EE%F1%EA%E2%E0"
    # пробел - %20, % - %25 (не путается с процент-кодированием)
    assert _quote_path_segment("файл 100%.zip") == "%D1%84%D0%B0%D0%B9%D0%BB%20100%25.zip"
    # символ вне cp1251 (греческая буква) - UTF-8 в любом случае
    assert _quote_path_segment("β") == "%CE%B2"
    assert _quote_path_segment("β", encoding="cp1251") == "%CE%B2"
    # пустой сегмент
    assert _quote_path_segment("") == ""


def test_build_download_url_archive_folder_by_machine() -> None:
    """Задача 22 (баг-фикс 2): без Path ссылка - <base>/Archive/<Dir>/<маска>.zip.

    Баг-репорт: папка архива бралась из machines.Name и кодировалась
    http://MES1:8080/Archive/W2200%2872739%29/141226-2ch1.zip, а на
    сервере папка - machines.Dir (updateServerDir -> CompressFile:
    Name = «W2200(72739)» - подпись «Установка», Dir = «W2200» - папка):
    должно быть http://MES1:8080/Archive/W2200/141226-2ch1.zip.
    """
    expected = "http://mes1:8080/Archive/Saunders2/151226ch2.zip"

    # числовой Machine + machines (8: Name=Saunders2, Dir=Saunders2)
    assert (
        build_download_url(
            "http://mes1:8080",
            "",
            "151226ch2.mdb",
            machine="8",
            machines={"8": {"name": "Saunders2", "dir": "Saunders2"}},
        )
        == expected
    )
    # Dir важнее Name: у W2200 Name с серийником в скобках, Dir - без него
    assert (
        build_download_url(
            "http://mes1:8080",
            "",
            "141226-2ch1.mdb",
            machine="2",
            machines={"2": {"name": "W2200(72739)", "dir": "W2200"}},
        )
        == "http://mes1:8080/Archive/W2200/141226-2ch1.zip"
    )
    # без Dir (пустая/NULL) папка - Name: базы без колонки Dir
    assert (
        build_download_url(
            "http://mes1:8080",
            "",
            "151226ch2.mdb",
            machine="8",
            machines={"8": {"name": "Saunders2", "dir": ""}},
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
            machines={"8": {"name": "Saunders2", "dir": "Saunders2"}},
        )
        == "http://mes1:8080/Archive/Saunders1/261225_L.zip"
    )


def test_machine_folder_helpers() -> None:
    """Задача 22: _machine_folder/_load_machine_info - папка из machines.Dir."""
    machines = {
        "8": {"name": "Saunders2", "dir": "Saunders2"},
        "2": {"name": "W2200(72739)", "dir": "W2200"},
    }
    assert _machine_folder("8", machines) == "Saunders2"
    # Dir важнее Name: папка архива - не подпись «Установка»
    assert _machine_folder("2", machines) == "W2200"
    # без Dir - запас Name (базы без колонки Dir)
    assert _machine_folder("8", {"8": {"name": "Saunders2", "dir": ""}}) == "Saunders2"
    assert _machine_folder("Saunders1", None) == "Saunders1"  # нечисловое - как есть
    assert _machine_folder("W2200-1", {}) == "W2200-1"
    assert _machine_folder("8", {}) == ""  # число без machines - не угадать
    assert _machine_folder("", machines) == ""
    assert _machine_folder(None, None) == ""
    # пробелы убираются, ключ словаря без учета регистра
    assert _machine_folder(" 8 ", machines) == "Saunders2"

    # _load_machine_info: без таблицы machines - пусто, не ошибка
    class _NoTables:
        def list_tables(self, database=None):  # noqa: ANN001, N802
            return []

        def list_columns(self, table, database=None):  # noqa: ANN001, N802
            raise AssertionError("не должно дойти до колонок")

        def select(self, sql, params=None):  # noqa: ANN001, ARG002, N802
            raise AssertionError("не должно дойти до select")

    assert _load_machine_info(_NoTables(), kind="sqlite") == {}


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
    """Задача 22 (баг-фикс 2): files без Path -> папка ссылки из machines.Dir.

    Как в Main: Files.WriteToDBSyncFiles пишет в files исходное имя
    (141226-2ch1.mdb) и числовой Machine_Type, колонки Path нет. Ссылка
    строится через machines.Dir (папка на сервере) и zip-маску имени,
    а machines.Name (GetMachineByID) остается только подписью в колонке
    «Установка»: Name = «W2200(72739)», Dir = «W2200» ->
    /Archive/W2200/141226-2ch1.zip; кириллица в имени файла - байтами
    UTF-8 (баг-фикс 3: RFC 3986, Tomcat 8+; cp1251-ссылку сервер
    отвергал с ошибкой).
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
    assert body["total"] == 4
    by_name = {item["name"]: item for item in body["items"]}

    # строка из баг-репорта: 151226ch2.mdb, Machine=8 -> Dir=Saunders2
    first = by_name["151226ch2.mdb"]
    assert first["machine"] == "8"
    assert first["machine_name"] == "Saunders2"
    assert first["path"] == ""  # колонки Path в таблице нет -> папка из machines.Dir
    assert first["download_url"] == f"{archive_server}/Archive/Saunders2/151226ch2.zip"

    second = by_name["261225_L.mdb"]
    assert second["machine_name"] == "Saunders1"
    assert second["download_url"] == f"{archive_server}/Archive/Saunders1/261225_L.zip"

    # баг-репорт 2: папка - Dir, а не Name; скобки не кодируются %28%29
    w2200 = by_name["141226-2ch1.mdb"]
    assert w2200["machine"] == "2"
    assert w2200["machine_name"] == "W2200(72739)"  # подпись - Name с серийником
    assert w2200["download_url"] == f"{archive_server}/Archive/W2200/141226-2ch1.zip"

    # баг-фикс 3: кириллица в имени файла - байтами UTF-8 (RFC 3986,
    # Tomcat 8+; cp1251-ссылку сервер MES1 отвергал с ошибкой)
    cyrillic = by_name["26-6548_послб1.mdb"]
    assert cyrillic["machine_name"] == "W5250(42358)"
    assert (
        cyrillic["download_url"]
        == f"{archive_server}/Archive/W5250/26-6548_"
        "%D0%BF%D0%BE%D1%81%D0%BB%D0%B11.zip"
    )


def test_download_route_machine_folder(
    client: TestClient, archive_server: str, tmp_path: Path
) -> None:
    """Задача 22: POST /download строит ссылку по Machine + machines.Dir.

    Пример из баг-репорта: на сервер уходило http://MES1:8080/151226ch2.mdb,
    а должно http://mes1:8080/Archive/Saunders2/151226ch2.zip. Папку дает
    machines.Dir по числовому Machine (через connection_id), нечисловое
    Machine - само имя папки; числовой Machine без machines - корень
    архива /Archive. Скачанный zip распаковывается, исходное расширение
    (.mdb) - у файла внутри архива.
    """
    server_id = client.post(
        "/api/http-servers", json={"name": "НПК-2", "base_url": archive_server}
    ).json()["id"]
    # архив на «сервере приложений»: /Archive/Saunders2/151226ch2.zip
    zip_dir = tmp_path / "Archive" / "Saunders2"
    zip_dir.mkdir(parents=True, exist_ok=True)
    _make_zip(zip_dir / "151226ch2.zip", {"151226ch2.db": _sqlite_bytes()})

    # 1) нечисловое Machine (без БД) - само имя папки архива
    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={"name": "151226ch2.mdb", "machine": "Saunders2", "connect": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["url"] == f"{archive_server}/Archive/Saunders2/151226ch2.zip"
    assert body["connections_created"] == 1
    assert body["extracted"][0]["filename"] == "151226ch2.db"  # распакован исходный файл

    # 2) числовой Machine + БД с machines (connection_id) -> папка из machines.Dir
    measure_db = tmp_path / "main_files.db"
    _prepare_main_files_db(measure_db)
    conn_id = client.post(
        "/api/connections",
        json={"name": "main-files", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
    ).json()["id"]
    # архив на «сервере приложений» в папке Dir = W2200 (не Name!):
    # /Archive/W2200/141226-2ch1.zip
    w2200_dir = tmp_path / "Archive" / "W2200"
    w2200_dir.mkdir(parents=True, exist_ok=True)
    _make_zip(w2200_dir / "141226-2ch1.zip", {"141226-2ch1.db": _sqlite_bytes()})
    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={
            "name": "141226-2ch1.mdb",
            "machine": "2",
            "connection_id": conn_id,
            "connect": False,
        },
    )
    assert response.status_code == 200
    # Dir = W2200, а не Name = W2200(72739): папка без серийника
    assert (
        response.json()["url"]
        == f"{archive_server}/Archive/W2200/141226-2ch1.zip"
    )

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


def test_download_cyrillic_utf8_primary_and_cp1251_fallback(
    client: TestClient, archive_server: str, tmp_path: Path
) -> None:
    """Кириллица: основная ссылка - UTF-8 (баг-фикс 3), при отказе сервера
    «Скачать и подключить» повторяет запрос в cp1251 (старые серверы Main).

    Тестовый HTTP-сервер из фикстуры декодирует путь как UTF-8 (unquote по
    умолчанию) - как Tomcat 8 с URIEncoding=UTF-8: архив скачивается по
    основной UTF-8 ссылке с первой попытки. Запасной сценарий - отдельный
    «старый» сервер Main (страницы Windows-1251, путь декодирует cp1251):
    UTF-8-ссылка получает 404, архив скачивается по запасной cp1251-ссылке,
    итоговый url - рабочая ссылка.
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
    # архив на «сервере приложений» (UTF-8-декодирующем): папка - machines.Dir
    zip_dir = tmp_path / "Archive" / "W5250"
    zip_dir.mkdir(parents=True, exist_ok=True)
    _make_zip(zip_dir / "26-6548_послб1.zip", {"26-6548_послб1.db": _sqlite_bytes()})

    # 1) современный сервер (декодирует UTF-8): основная UTF-8-ссылка
    #    проходит сразу - без запасных попыток
    response = client.post(
        f"/api/http-servers/{server_id}/download",
        json={
            "name": "26-6548_послб1.mdb",
            "machine": "5",
            "connection_id": conn_id,
            "connect": True,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["url"] == (
        f"{archive_server}/Archive/W5250/26-6548_"
        "%D0%BF%D0%BE%D1%81%D0%BB%D0%B11.zip"
    )
    assert body["connections_created"] == 1
    assert body["extracted"][0]["filename"] == "26-6548_послб1.db"

    # 2) «старый» сервер Main (декодирует cp1251): основная UTF-8-ссылка
    #    получает 404, срабатывает запасная cp1251 - итоговый url - она
    legacy_root = tmp_path / "legacy_root"
    legacy_zip_dir = legacy_root / "Archive" / "W5250"
    legacy_zip_dir.mkdir(parents=True, exist_ok=True)
    _make_zip(legacy_zip_dir / "26-6548_послб1.zip", {"26-6548_послб1.db": _sqlite_bytes()})
    _LegacyCp1251Handler.serve_root = legacy_root
    legacy_server = ThreadingHTTPServer(("127.0.0.1", 0), _LegacyCp1251Handler)
    legacy_thread = threading.Thread(target=legacy_server.serve_forever, daemon=True)
    legacy_thread.start()
    legacy_host, legacy_port = legacy_server.server_address
    try:
        legacy_server_id = client.post(
            "/api/http-servers",
            json={"name": "НПК-2 legacy", "base_url": f"http://{legacy_host}:{legacy_port}"},
        ).json()["id"]
        response = client.post(
            f"/api/http-servers/{legacy_server_id}/download",
            json={
                "name": "26-6548_послб1.mdb",
                "machine": "5",
                "connection_id": conn_id,
                "connect": True,
            },
        )
        assert response.status_code == 200
        body = response.json()
        # UTF-8 не понялась cp1251-сервером, сработал запасной вариант
        assert body["url"] == (
            f"http://{legacy_host}:{legacy_port}/Archive/W5250/26-6548_"
            "%EF%EE%F1%EB%E11.zip"
        )
        assert body["connections_created"] == 1
        assert body["extracted"][0]["filename"] == "26-6548_послб1.db"
    finally:
        legacy_server.shutdown()
        legacy_server.server_close()
        legacy_thread.join(timeout=5)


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
