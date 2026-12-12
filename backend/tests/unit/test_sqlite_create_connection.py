"""Тесты создания новой БД SQLite и защиты служебной БД (Этап 20).

Создание файла БД по флагу params.create_new при добавлении подключения,
ошибки существующего файла/каталога и запрет открывать служебную БД
сервера как пользовательское подключение.
"""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def test_create_new_sqlite_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    new_db = tmp_path / "measurements" / "new.db"
    new_db.parent.mkdir()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            resp = client.post(
                "/api/connections",
                json={
                    "name": "test-db",
                    "kind": "sqlite",
                    "params": {"file_path": str(new_db), "create_new": True},
                },
            )
            assert resp.status_code == 201, resp.text
            created = resp.json()
            # флаг create_new - разовое действие, в params не сохраняется
            assert "create_new" not in created["params"]

            # файл БД создан
            assert new_db.is_file()

            # новая БД отвечает через адаптер: список таблиц пуст, но без ошибок
            tables_resp = client.get(f"/api/connections/{created['id']}/tables")
            assert tables_resp.status_code == 200
            assert tables_resp.json() == []

            # в новую БД можно создать таблицу (SQL-запросы) и увидеть ее в списке
            exec_resp = client.post(
                f"/api/connections/{created['id']}/query",
                json={"sql": "CREATE TABLE demo (id INTEGER PRIMARY KEY, note TEXT)"},
            )
            assert exec_resp.status_code == 200, exec_resp.text
            tables_resp = client.get(f"/api/connections/{created['id']}/tables")
            assert tables_resp.status_code == 200
            assert [item["name"] for item in tables_resp.json()] == ["demo"]
    finally:
        get_settings.cache_clear()


def test_create_new_sqlite_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    existing = tmp_path / "existing.db"
    conn = sqlite3.connect(existing)
    conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            # файл уже существует
            resp = client.post(
                "/api/connections",
                json={
                    "name": "dup",
                    "kind": "sqlite",
                    "params": {"file_path": str(existing), "create_new": True},
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "sqlite_file_exists"

            # недостающие каталоги создаются автоматически (Этап 22):
            # новая БД сразу в нужной папке без ручной подготовки
            nested = tmp_path / "missing" / "x.db"
            resp = client.post(
                "/api/connections",
                json={
                    "name": "no-dir",
                    "kind": "sqlite",
                    "params": {"file_path": str(nested), "create_new": True},
                },
            )
            assert resp.status_code == 201, resp.text
            assert nested.is_file()

            # create_new в режиме папки без имени файла недоступен
            resp = client.post(
                "/api/connections",
                json={
                    "name": "folder-mode",
                    "kind": "sqlite",
                    "params": {"folder_path": str(tmp_path), "create_new": True},
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "invalid_sqlite_target"
    finally:
        get_settings.cache_clear()


def test_create_new_sqlite_db_in_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Этап 22: новая БД в выбранной папке - подключение работает с папкой,
    файл создается в ней и подхватывается как отдельная база в дереве."""
    folder = tmp_path / "storage"
    folder.mkdir()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            resp = client.post(
                "/api/connections",
                json={
                    "name": "folder-with-new-db",
                    "kind": "sqlite",
                    "params": {
                        "folder_path": str(folder),
                        "create_new": True,
                        "new_db_name": "measurements",
                    },
                },
            )
            assert resp.status_code == 201, resp.text
            created = resp.json()
            # разовые флаги создания не сохраняются в params
            assert "create_new" not in created["params"]
            assert "new_db_name" not in created["params"]

            # файл создан в выбранной папке, расширение .db добавлено
            new_file = folder / "measurements.db"
            assert new_file.is_file()

            # новая БД видна в списке баз подключенной папки
            dbs_resp = client.get(f"/api/connections/{created['id']}/databases")
            assert dbs_resp.status_code == 200
            assert "measurements.db" in dbs_resp.json()

            # в новую БД можно писать: квалифицированное имя файл.таблица
            exec_resp = client.post(
                f"/api/connections/{created['id']}/query",
                json={"sql": 'CREATE TABLE "measurements.db".demo (id INTEGER PRIMARY KEY)'},
            )
            assert exec_resp.status_code == 200, exec_resp.text
            tables_resp = client.get(
                f"/api/connections/{created['id']}/tables",
                params={"database": "measurements.db"},
            )
            assert tables_resp.status_code == 200
            assert [item["name"] for item in tables_resp.json()] == ["demo"]
    finally:
        get_settings.cache_clear()


def test_create_new_sqlite_db_in_folder_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "storage"
    folder.mkdir()
    (folder / "existing.db").write_bytes(b"")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            # имя файла не указано
            resp = client.post(
                "/api/connections",
                json={
                    "name": "no-name",
                    "kind": "sqlite",
                    "params": {"folder_path": str(folder), "create_new": True},
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "invalid_sqlite_target"

            # имя файла уже существует в папке
            resp = client.post(
                "/api/connections",
                json={
                    "name": "dup-in-folder",
                    "kind": "sqlite",
                    "params": {
                        "folder_path": str(folder),
                        "create_new": True,
                        "new_db_name": "existing.db",
                    },
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "sqlite_file_exists"

            # имя файла не может содержать путь (обход выбранной папки)
            resp = client.post(
                "/api/connections",
                json={
                    "name": "escape",
                    "kind": "sqlite",
                    "params": {
                        "folder_path": str(folder),
                        "create_new": True,
                        "new_db_name": "../escape.db",
                    },
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "sqlite_invalid_db_name"
    finally:
        get_settings.cache_clear()


def test_create_new_sqlite_in_missing_folder_and_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Этап 22: файл без расширения получает .db; несуществующая папка создается."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            # путь без расширения -> file.db
            noext = tmp_path / "plain"
            resp = client.post(
                "/api/connections",
                json={
                    "name": "no-ext",
                    "kind": "sqlite",
                    "params": {"file_path": str(noext), "create_new": True},
                },
            )
            assert resp.status_code == 201, resp.text
            assert Path(str(noext) + ".db").is_file()
            # сам файл plain не появился
            assert not noext.exists()

            # несуществующая папка в пути создается автоматически
            deep = tmp_path / "a" / "b" / "deep.db"
            resp = client.post(
                "/api/connections",
                json={
                    "name": "deep",
                    "kind": "sqlite",
                    "params": {"file_path": str(deep), "create_new": True},
                },
            )
            assert resp.status_code == 201, resp.text
            assert deep.is_file()
    finally:
        get_settings.cache_clear()


def test_create_new_sqlite_folder_instead_of_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Этап 24: при создании новой БД в режиме одного файла путь указывает на
    существующую папку (ее выбрали в обозревателе) - понятная ошибка
    sqlite_target_is_folder вместо вводящего в заблуждение «Файл БД уже
    существует» с подсказкой про режим «Папка»."""
    folder = tmp_path / "storage"
    folder.mkdir()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            resp = client.post(
                "/api/connections",
                json={
                    "name": "folder-as-file",
                    "kind": "sqlite",
                    "params": {"file_path": str(folder), "create_new": True},
                },
            )
            assert resp.status_code == 400
            error = resp.json()["error"]
            assert error["code"] == "sqlite_target_is_folder"
            # подсказка упоминает режим «Папка» и имя файла
            assert "Папка" in error["message"]
            assert "имя файла" in error["message"]

            # штатный путь: та же папка в режиме «Папка» + имя нового файла
            resp = client.post(
                "/api/connections",
                json={
                    "name": "folder-ok",
                    "kind": "sqlite",
                    "params": {
                        "folder_path": str(folder),
                        "create_new": True,
                        "new_db_name": "fresh",
                    },
                },
            )
            assert resp.status_code == 201, resp.text
            assert (folder / "fresh.db").is_file()
    finally:
        get_settings.cache_clear()


def test_service_db_is_forbidden_as_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            # прямое указание файла служебной БД
            resp = client.post(
                "/api/connections",
                json={
                    "name": "service-hijack",
                    "kind": "sqlite",
                    "params": {"file_path": str(service_db)},
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "sqlite_service_db_forbidden"

            # то же с флагом создания
            resp = client.post(
                "/api/connections",
                json={
                    "name": "service-hijack-2",
                    "kind": "sqlite",
                    "params": {
                        "file_path": str(service_db.resolve()),
                        "create_new": True,
                    },
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "sqlite_service_db_forbidden"
    finally:
        get_settings.cache_clear()
