"""Тесты пакетного создания задач синхронизации по нескольким таблицам.

Проверяются:
- автовыбор таблицы приемника по совпадению имени базы и таблицы (без учета
  регистра), в том числе для подключений разных типов;
- ключи из первичного ключа источника и переход на replace без ключа;
- пропуск пар без приемника, уникальность имен задач;
- прогон созданных задач (межтиповая синхронизация SQLite -> SQLite и
  SQLite -> DBF);
- REST-эндпоинт POST /api/sync/tasks/batch.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import dbf
import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError

from app.core.config import get_settings
from app.db.init_db import apply_schema
from app.models.sync import SyncTaskBatchCreate
from app.services.connections import create_connection
from app.services.pool import ConnectionPoolManager
from app.services.sync_batch import create_sync_tasks_batch

BATCH_MODEL: TypeAdapter[SyncTaskBatchCreate] = TypeAdapter(SyncTaskBatchCreate)

SRC_DDL = """
CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
INSERT INTO users (id, name) VALUES (1, 'Анна'), (2, 'Борис');
CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, total REAL);
INSERT INTO orders (id, user_id, total) VALUES (1, 1, 100.0);
CREATE TABLE logs (message TEXT);
"""


def _make_folder_connection(root: Path, name: str, db_path: Path, files: dict[str, str]):
    """Подключение-папка SQLite: каждый файл - отдельная база."""
    folder = root / name
    folder.mkdir()
    for file_name, ddl in files.items():
        conn = sqlite3.connect(folder / file_name)
        conn.executescript(ddl)
        conn.commit()
        conn.close()
    return create_connection(name, "sqlite", {"folder_path": str(folder)}, db_path=db_path)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    service_db = tmp_path / "service.db"
    conn = sqlite3.connect(service_db)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    get_settings.cache_clear()

    # Источник и приемник - папки SQLite с одинаковым именем базы "main.db":
    # в приемнике users совпадает по имени в другом регистре, orders нет,
    # extra - лишняя таблица другого имени.
    src_conn = _make_folder_connection(tmp_path, "src", service_db, {"main.db": SRC_DDL})
    dst_conn = _make_folder_connection(
        tmp_path,
        "dst",
        service_db,
        {"main.db": """
                CREATE TABLE USERS (id INTEGER PRIMARY KEY, name TEXT);
                INSERT INTO USERS (id, name) VALUES (2, 'Старое имя');
                CREATE TABLE extra (id INTEGER PRIMARY KEY);
            """},
    )
    return {
        "db": service_db,
        "src": src_conn,
        "dst": dst_conn,
        "src_folder": tmp_path / "src",
        "dst_folder": tmp_path / "dst",
        "pool": ConnectionPoolManager(),
    }


def _batch(
    env: dict,
    tables: list[str],
    *,
    mode: str = "upsert",
    targets: dict[str, str] | None = None,
    run: bool = False,
    prefix: str = "Пакет",
    source_database: str | None = "main.db",
    target_database: str | None = "main.db",
    options: dict | None = None,
) -> dict:
    pairs = []
    for table in tables:
        target_table = (targets or {}).get(table, "")
        pairs.append(
            {
                "source": {
                    "connection_id": env["src"].id,
                    "database": source_database,
                    "table": table,
                },
                "target": {
                    "connection_id": env["dst"].id,
                    "database": target_database,
                    "table": target_table or None,
                },
            }
        )
    payload_options = {"batch_size": 100}
    if options:
        payload_options.update(options)
    payload = BATCH_MODEL.validate_python(
        {
            "name_prefix": prefix,
            "pairs": pairs,
            "mode": mode,
            "auto_add_columns": True,
            "options": payload_options,
            "run": run,
        }
    )
    return create_sync_tasks_batch(payload, env["pool"], db_path=env["db"], user="tester")


def _folder_rows(folder: Path, database: str, sql: str) -> list[tuple]:
    conn = sqlite3.connect(folder / database)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


# ---------- Автовыбор приемника по совпадению имени базы и таблицы ----------


def test_auto_match_by_database_and_table_name(env: dict) -> None:
    report = _batch(env, ["users", "orders"])
    created = {item["table"]: item for item in report["created"]}
    # users совпала по имени (без учета регистра) в одноименной базе main.db
    assert created["users"]["target_table"] == "USERS"
    assert created["users"]["auto_matched"] is True
    assert created["users"]["key_columns"] == ["id"]
    # orders в приемнике нет - пара пропущена с причиной
    assert [item["table"] for item in report["skipped"]] == ["orders"]
    assert "не найдена таблица с тем же именем" in report["skipped"][0]["reason"]


def test_auto_match_prefers_same_named_database(env: dict) -> None:
    # В приемнике появляется база с другим именем: автовыбор без указанной базы
    # должен взять базу с тем же именем, что и у источника (main.db), а не
    # первую попавшуюся с подходящей таблицей (other.db).
    other = env["dst_folder"] / "other.db"
    conn = sqlite3.connect(other)
    conn.executescript("CREATE TABLE orders (id INTEGER PRIMARY KEY, total REAL)")
    conn.commit()
    conn.close()
    report = _batch(env, ["users", "orders"], target_database=None)
    created = {item["table"]: item for item in report["created"]}
    assert created["users"]["target_table"] == "USERS"
    # orders есть только в other.db - совпадающей базы main.db в приемнике нет,
    # поэтому пара пропущена, а не взята из чужой базы
    assert "orders" in {item["table"] for item in report["skipped"]}


def test_explicit_target_overrides_auto_match(env: dict) -> None:
    report = _batch(env, ["users"], targets={"users": "extra"})
    assert report["skipped"] == []
    item = report["created"][0]
    assert item["target_table"] == "extra"
    assert item["auto_matched"] is False


def test_views_are_not_matched_as_targets(env: dict) -> None:
    # Таблицы logs в приемнике нет, есть только представление - оно не совпадает
    conn = sqlite3.connect(env["dst_folder"] / "main.db")
    conn.executescript("CREATE VIEW v_logs AS SELECT message FROM extra")
    conn.commit()
    conn.close()
    report = _batch(env, ["logs"])
    assert report["created"] == []
    assert report["skipped"] and report["skipped"][0]["table"] == "logs"


# ---------- Режим и ключи ----------


def test_keyed_mode_falls_back_to_replace_without_pk(env: dict) -> None:
    conn = sqlite3.connect(env["dst_folder"] / "main.db")
    conn.executescript("CREATE TABLE logs (message TEXT)")
    conn.commit()
    conn.close()
    report = _batch(env, ["logs"], mode="upsert")
    item = report["created"][0]
    assert item["mode"] == "replace"
    assert item["key_columns"] == []
    assert "нет первичного ключа" in item["notes"][0]


def test_keys_missing_in_target_blocks_pair(env: dict) -> None:
    conn = sqlite3.connect(env["dst_folder"] / "main.db")
    conn.executescript("CREATE TABLE orders (user_id INTEGER NOT NULL, total REAL)")
    conn.commit()
    conn.close()
    report = _batch(env, ["orders"], mode="upsert")
    assert report["created"] == []
    assert "ключевые колонки" in report["skipped"][0]["reason"]


def test_unknown_mode_is_rejected(env: dict) -> None:
    with pytest.raises(ValidationError):
        BATCH_MODEL.validate_python(
            {
                "name_prefix": "Пакет",
                "pairs": [
                    {
                        "source": {
                            "connection_id": env["src"].id,
                            "database": "main.db",
                            "table": "users",
                        },
                        "target": {
                            "connection_id": env["dst"].id,
                            "database": "main.db",
                            "table": None,
                        },
                    }
                ],
                "mode": "unknown",
            }
        )


# ---------- Имена задач и дубликаты ----------


def test_task_names_are_unique_with_suffixes(env: dict) -> None:
    first = _batch(env, ["users"], prefix="Пакет")
    second = _batch(env, ["users"], prefix="Пакет")
    names = {item["task_name"] for item in first["created"] + second["created"]}
    assert len(names) == 2
    assert any(name.endswith("#2") for name in names)


def test_duplicate_pairs_are_deduplicated(env: dict) -> None:
    report = _batch(env, ["users", "USERS", "users"])
    assert len(report["created"]) == 1
    assert report["created"][0]["table"] == "users"


def test_source_table_must_exist(env: dict) -> None:
    report = _batch(env, ["no_such_table"])
    assert report["created"] == []
    assert "не найдена" in report["skipped"][0]["reason"]


def test_missing_connection_is_reported_as_skipped(env: dict) -> None:
    payload = BATCH_MODEL.validate_python(
        {
            "name_prefix": "Пакет",
            "pairs": [
                {
                    "source": {
                        "connection_id": 999999,
                        "database": None,
                        "table": "users",
                    },
                    "target": {
                        "connection_id": env["dst"].id,
                        "database": None,
                        "table": None,
                    },
                }
            ],
            "mode": "upsert",
        }
    )
    report = create_sync_tasks_batch(payload, env["pool"], db_path=env["db"], user="tester")
    assert report["created"] == []
    assert len(report["skipped"]) == 1


def test_batch_validates_prefix(env: dict) -> None:
    with pytest.raises(ValidationError):
        BATCH_MODEL.validate_python({"name_prefix": "", "pairs": [], "mode": "upsert"})


# ---------- Прогон: мультивыбор с немедленным запуском ----------


def test_batch_run_transfers_data_multiple_tables(env: dict) -> None:
    report = _batch(env, ["users", "orders"], run=True)
    runs = {item["table"]: item for item in report["runs"]}
    # users: строка 2 обновилась по ключу, строка 1 вставилась
    assert runs["users"]["status"] == "ok"
    assert runs["users"]["inserted"] == 1
    assert runs["users"]["updated"] == 1
    rows = _folder_rows(env["dst_folder"], "main.db", "SELECT id, name FROM USERS ORDER BY id")
    assert rows == [(1, "Анна"), (2, "Борис")]
    # orders отсутствовала в приемнике и была пропущена - прогона для нее нет
    assert "orders" not in runs


# ---------- Этап 24: создание отсутствующих таблиц приемника ----------


def test_batch_creates_missing_target_tables(env: dict) -> None:
    """Этап 24: при create_target_table=True таблицы без совпадения не
    пропускаются - для них создаются задачи, а таблица появляется в приемнике
    при первом прогоне."""
    report = _batch(env, ["users", "orders"], run=True, options={"create_target_table": True})
    assert report["skipped"] == []
    created = {item["table"]: item for item in report["created"]}
    # users совпала по имени (без учета регистра) - обычная задача
    assert created["users"]["target_table"] == "USERS"
    assert created["users"]["auto_matched"] is True
    # orders в приемнике нет: задача с именем источника и опцией создания
    assert created["orders"]["target_table"] == "orders"
    assert any("будет создана" in note for note in created["orders"]["notes"])
    # прогон создал таблицу orders в приемнике и перенес данные
    runs = {item["table"]: item for item in report["runs"]}
    assert runs["orders"]["status"] == "ok"
    assert runs["orders"]["inserted"] == 1
    rows = _folder_rows(env["dst_folder"], "main.db", "SELECT id, total FROM orders ORDER BY id")
    assert rows == [(1, 100.0)]


# ---------- Межтиповая синхронизация: SQLite -> DBF ----------


def test_batch_cross_type_sqlite_to_dbf(env: dict, tmp_path: Path) -> None:
    # Приемник - папка файлов DBF: таблица users совпадает по имени,
    # синхронизация идет между источниками разных типов (sqlite -> dbf).
    dbf_dir = tmp_path / "dbf"
    dbf_dir.mkdir()
    tbl = dbf.Table(
        str(dbf_dir / "users.dbf"),
        "ID N(8,0); NAME C(30)",
        codepage="cp1251",
    )
    tbl.open(mode=dbf.READ_WRITE)
    tbl.append((2, "Старое имя"))
    tbl.close()
    dbf_conn = create_connection(
        "dbf-dst",
        "dbf",
        {"folder_path": str(dbf_dir), "encoding": "cp1251"},
        db_path=env["db"],
    )

    payload = BATCH_MODEL.validate_python(
        {
            "name_prefix": "Кросс",
            "pairs": [
                {
                    "source": {
                        "connection_id": env["src"].id,
                        "database": "main.db",
                        "table": "users",
                    },
                    "target": {
                        "connection_id": dbf_conn.id,
                        "database": None,
                        "table": None,
                    },
                }
            ],
            "mode": "upsert",
            "run": True,
        }
    )
    report = create_sync_tasks_batch(payload, env["pool"], db_path=env["db"], user="tester")
    assert report["skipped"] == []
    item = report["created"][0]
    assert item["auto_matched"] is True
    assert item["target_table"] == "users"
    run = report["runs"][0]
    assert run["status"] == "ok", run
    assert run["inserted"] == 1
    assert run["updated"] == 1

    # Данные действительно перенесены в DBF (порядок строк не гарантирован:
    # обновление меняет строку на месте, вставка идет в конец файла)
    check = dbf.Table(str(dbf_dir / "users.dbf"), codepage="cp1251")
    check.open(mode=dbf.READ_ONLY)
    rows = sorted((int(rec.ID), str(rec.NAME).strip()) for rec in check)
    check.close()
    assert rows == [(1, "Анна"), (2, "Борис")]


# ---------- REST API ----------


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    service_db = tmp_path / "service.db"
    conn = sqlite3.connect(service_db)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    from app.main import create_app

    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


@pytest.fixture()
def auth_client(tmp_path: Path, auth_required, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Приложение с включенной авторизацией (пакет доступен роли editor+)."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "svc-auth.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    from app.main import create_app

    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def _register_folder_api(client: TestClient, tmp_path: Path, name: str, ddl: str) -> dict:
    folder = tmp_path / ("api_" + name)
    folder.mkdir()
    conn = sqlite3.connect(folder / "main.db")
    conn.executescript(ddl)
    conn.commit()
    conn.close()
    resp = client.post(
        "/api/connections",
        json={"name": name, "kind": "sqlite", "params": {"folder_path": str(folder)}},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_api_batch_creates_tasks_and_runs(tmp_path: Path, client: TestClient) -> None:
    src = _register_folder_api(client, tmp_path, "api-src", SRC_DDL)
    dst = _register_folder_api(
        client,
        tmp_path,
        "api-dst",
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER, total REAL);
        """,
    )
    body = {
        "name_prefix": "Ночная копия",
        "pairs": [
            {
                "source": {"connection_id": src["id"], "database": "main.db", "table": "users"},
                "target": {"connection_id": dst["id"], "database": "main.db", "table": None},
            },
            {
                "source": {"connection_id": src["id"], "database": "main.db", "table": "orders"},
                "target": {"connection_id": dst["id"], "database": "main.db", "table": None},
            },
        ],
        "mode": "upsert",
        "run": True,
    }
    resp = client.post("/api/sync/tasks/batch", json=body)
    assert resp.status_code == 201, resp.text
    report = resp.json()
    assert len(report["created"]) == 2
    assert report["skipped"] == []
    assert all(item["auto_matched"] for item in report["created"])
    assert {run["status"] for run in report["runs"]} == {"ok"}

    # Задачи появились в общем списке
    tasks = client.get("/api/sync/tasks").json()
    names = {task["name"] for task in tasks}
    assert "Ночная копия: users" in names
    assert "Ночная копия: orders" in names

    # Прогоны записались в журнал
    runs = client.get("/api/sync/runs").json()
    assert len(runs) >= 2

    # Данные перенесены
    conn = sqlite3.connect(tmp_path / "api_api-dst" / "main.db")
    try:
        users = conn.execute("SELECT id, name FROM users ORDER BY id").fetchall()
        orders = conn.execute("SELECT id, total FROM orders ORDER BY id").fetchall()
    finally:
        conn.close()
    assert users == [(1, "Анна"), (2, "Борис")]
    assert orders == [(1, 100.0)]


def test_api_batch_requires_editor(tmp_path: Path, auth_client: TestClient) -> None:
    # Вход обязателен: без токена пакет недоступен
    resp = auth_client.post("/api/sync/tasks/batch", json={"name_prefix": "x", "pairs": []})
    assert resp.status_code == 401

    def _login(login: str, password: str) -> str:
        response = auth_client.post("/api/auth/login", json={"login": login, "password": password})
        assert response.status_code == 200, response.text
        return response.json()["access_token"]

    def _headers(token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    admin_token = _login("admin", "admin")
    created = auth_client.post(
        "/api/users",
        json={"login": "viewer1", "password": "pass-1234", "role": "viewer"},
        headers=_headers(admin_token),
    )
    assert created.status_code == 201, created.text
    viewer_token = _login("viewer1", "pass-1234")

    # Зарегистрируем источник и приемник от admin, пакет от viewer запрещен
    folder = tmp_path / "batch-ro"
    folder.mkdir()
    conn = sqlite3.connect(folder / "main.db")
    conn.executescript(SRC_DDL)
    conn.commit()
    conn.close()
    src = auth_client.post(
        "/api/connections",
        json={"name": "src", "kind": "sqlite", "params": {"folder_path": str(folder)}},
        headers=_headers(admin_token),
    ).json()
    body = {
        "name_prefix": "Копия",
        "pairs": [
            {
                "source": {"connection_id": src["id"], "database": "main.db", "table": "users"},
                "target": {"connection_id": src["id"], "database": "main.db", "table": None},
            }
        ],
        "mode": "upsert",
    }
    denied = auth_client.post("/api/sync/tasks/batch", json=body, headers=_headers(viewer_token))
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"
