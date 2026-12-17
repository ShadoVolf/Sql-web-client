"""Тесты редактора BLOB-полей (Этап 36).

Задача 1: BLOB-колонки не читаются из БД при загрузке таблиц - в строках
приходит заглушка, список BLOB-колонок - в blob_columns ответа.
Задача 2: точечное чтение/запись одной BLOB-ячейки (base64/NULL), поиск
и экспорт не трогают содержимое BLOB, заглушки не проходят в изменения.

Регресс MySQL: типы TINYBLOB/MEDIUMBLOB/LONGBLOB (COLUMN_TYPE приходит
из information_schema как есть) обязаны определяться как binary - без
этого их содержимое читалось страницей строк и кнопки «Открыть» не было
(ветка fix/blob-mysql-type-detection).
"""

import base64
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.values import family_of


def _prepare(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript("""
            CREATE TABLE docs (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                payload BLOB,
                preview BLOB
            );
            -- media повторяет типичную MySQL-таблицу с двоичными полями:
            -- имена типов MySQL приходят в COLUMN_TYPE как есть, SQLite
            -- допускает произвольные объявленные типы, поэтому таблица
            -- проверяет реальный путь LONGBLOB/MEDIUMBLOB/TINYBLOB.
            CREATE TABLE media (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                data LONGBLOB,
                thumb MEDIUMBLOB,
                icon TINYBLOB
            );
            """)
        rows = [
            (1, "first", b"\x00\x01\x02binary-data", None),
            (2, "second", None, b"PNG-data"),
            (3, "third", b"", b"also-binary"),
        ]
        conn.executemany("INSERT INTO docs (id, title, payload, preview) VALUES (?, ?, ?, ?)", rows)
        media_rows = [
            (1, "photo", b"\x89PNG-real-image-bytes", b"\xff\xd8\xffthumb", b"\x00icon"),
            (2, "empty", None, None, None),
        ]
        conn.executemany(
            "INSERT INTO media (id, name, data, thumb, icon) VALUES (?, ?, ?, ?, ?)",
            media_rows,
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "docs.db"
    _prepare(target)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/connections",
            json={"name": "docs", "kind": "sqlite", "params": {"file_path": str(target)}},
        )
        assert created.status_code == 201
        test_client.connection_id = created.json()["id"]
        yield test_client
    get_settings.cache_clear()


# --- Задача 1: страница строк без содержимого BLOB ----------------------


def test_rows_page_hides_blob_content(client: TestClient) -> None:
    """Значения BLOB-колонок заменены заглушкой, blob_columns перечислен."""
    conn_id = client.connection_id
    response = client.post(
        f"/api/connections/{conn_id}/rows",
        json={"table": "docs", "page": 1, "page_size": 10},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["blob_columns"] == ["payload", "preview"]
    assert len(body["rows"]) == 3
    by_id = {row["id"]: row for row in body["rows"]}
    # заполненный BLOB и NULL BLOB различаются заглушками
    assert by_id[1]["payload"] == "__blob__"
    assert by_id[2]["payload"] == "__blob_null__"
    # не-BLOB колонки читаются как раньше
    assert by_id[1]["title"] == "first"


def test_search_skips_blob_columns(client: TestClient) -> None:
    """Полнотекстовый поиск не ищет внутри BLOB (по title находит)."""
    conn_id = client.connection_id
    response = client.post(
        f"/api/connections/{conn_id}/rows",
        json={"table": "docs", "search": "binary-data"},
    )
    assert response.status_code == 200
    # содержимое payload не участвует в поиске
    assert response.json()["total"] == 0

    found = client.post(
        f"/api/connections/{conn_id}/rows",
        json={"table": "docs", "search": "second"},
    )
    assert found.status_code == 200
    assert found.json()["total"] == 1


def test_blob_placeholder_rejected_in_changes(client: TestClient) -> None:
    """Заглушка BLOB не проходит в пакет изменений - только редактор BLOB."""
    conn_id = client.connection_id
    response = client.post(
        f"/api/connections/{conn_id}/changes",
        json={
            "table": "docs",
            "updates": [
                {"key": {"id": 1}, "values": {"payload": "__blob__"}},
            ],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "value_validation"


def test_export_csv_marks_blob_columns(client: TestClient) -> None:
    """CSV-экспорт не выгружает содержимое BLOB, ставит <BLOB>."""
    conn_id = client.connection_id
    response = client.post(
        f"/api/connections/{conn_id}/export/csv",
        json={"table": "docs"},
    )
    assert response.status_code == 200
    text = response.content.decode("utf-8-sig")
    assert "binary-data" not in text
    assert "<BLOB>" in text


# --- Регресс MySQL: TINYBLOB/MEDIUMBLOB/LONGBLOB (fix/blob-mysql-type-detection) ---


def test_mysql_blob_type_names_are_binary() -> None:
    """MySQL COLUMN_TYPE с двоичными типами определяется как binary.

    До исправления _BINARY_TYPES содержал только точное имя "blob":
    tinyblob/mediumblob/longblob попадали в семейство text, их содержимое
    целиком читалось страницей строк (hex-кодирование через json_safe,
    мегабайты трафика) и кнопка «Открыть» не появлялась.
    """
    binary_types = [
        "blob",
        "tinyblob",
        "mediumblob",
        "longblob",
        "LONGBLOB",
        "long blob",  # произвольное объявление SQLite
        "varbinary(64)",
        "binary(16)",
        "image",
        "bytea",
        "rowversion",
    ]
    for type_name in binary_types:
        assert family_of(type_name) == "binary", type_name
    # текстовые типы не задеты защитной сетью «blob» в имени
    for type_name in ["text", "tinytext", "mediumtext", "longtext", "varchar(255)", "json"]:
        assert family_of(type_name) == "text", type_name


def test_mysql_blob_columns_lazy_loaded(client: TestClient) -> None:
    """Страница строк media не читает LONGBLOB/MEDIUMBLOB/TINYBLOB."""
    conn_id = client.connection_id
    response = client.post(
        f"/api/connections/{conn_id}/rows",
        json={"table": "media", "page": 1, "page_size": 10},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["blob_columns"] == ["data", "thumb", "icon"]
    by_id = {row["id"]: row for row in body["rows"]}
    # содержимое не приходит ни в каком виде - только заглушки
    assert by_id[1]["data"] == "__blob__"
    assert by_id[1]["thumb"] == "__blob__"
    assert by_id[2]["data"] == "__blob_null__"
    # hex-кодированных двоичных данных в ответе быть не должно
    assert "89504e47" not in response.text
    # не-BLOB колонки читаются как раньше
    assert by_id[1]["name"] == "photo"


def test_mysql_blob_cell_read_write(client: TestClient) -> None:
    """Точечный редактор работает с колонкой LONGBLOB."""
    conn_id = client.connection_id
    read = client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "media", "column": "data", "key": {"id": 1}},
    )
    assert read.status_code == 200
    assert base64.b64decode(read.json()["data_base64"]) == b"\x89PNG-real-image-bytes"

    written = client.post(
        f"/api/connections/{conn_id}/blob/write",
        json={
            "table": "media",
            "column": "thumb",
            "key": {"id": 2},
            "is_null": False,
            "data_base64": base64.b64encode(b"\x00\xffnew-thumb").decode("ascii"),
        },
    )
    assert written.status_code == 200
    read_back = client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "media", "column": "thumb", "key": {"id": 2}},
    )
    assert base64.b64decode(read_back.json()["data_base64"]) == b"\x00\xffnew-thumb"


def test_mysql_blob_search_and_export(client: TestClient) -> None:
    """Поиск и CSV-экспорт не трогают содержимое MySQL BLOB-колонок."""
    conn_id = client.connection_id
    found_by_name = client.post(
        f"/api/connections/{conn_id}/rows",
        json={"table": "media", "search": "photo"},
    )
    assert found_by_name.json()["total"] == 1

    search_inside_blob = client.post(
        f"/api/connections/{conn_id}/rows",
        json={"table": "media", "search": "PNG-real-image"},
    )
    assert search_inside_blob.json()["total"] == 0

    exported = client.post(
        f"/api/connections/{conn_id}/export/csv",
        json={"table": "media"},
    )
    assert exported.status_code == 200
    text = exported.content.decode("utf-8-sig")
    assert "PNG-real-image" not in text
    assert "<BLOB>" in text


# --- Задача 2: чтение и запись одной ячейки -----------------------------


def test_read_blob_cell_returns_base64(client: TestClient) -> None:
    conn_id = client.connection_id
    response = client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "docs", "column": "payload", "key": {"id": 1}},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["is_null"] is False
    assert body["size_bytes"] == len(b"\x00\x01\x02binary-data")
    assert base64.b64decode(body["data_base64"]) == b"\x00\x01\x02binary-data"


def test_read_blob_cell_null_and_empty(client: TestClient) -> None:
    conn_id = client.connection_id
    null_cell = client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "docs", "column": "payload", "key": {"id": 2}},
    )
    assert null_cell.status_code == 200
    assert null_cell.json()["is_null"] is True
    assert null_cell.json()["data_base64"] == ""

    empty_cell = client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "docs", "column": "payload", "key": {"id": 3}},
    )
    assert empty_cell.status_code == 200
    assert empty_cell.json()["is_null"] is False
    assert empty_cell.json()["size_bytes"] == 0


def test_write_blob_cell_bytes_and_null(client: TestClient) -> None:
    conn_id = client.connection_id
    payload = base64.b64encode(b"new-blob-content").decode("ascii")
    written = client.post(
        f"/api/connections/{conn_id}/blob/write",
        json={
            "table": "docs",
            "column": "payload",
            "key": {"id": 1},
            "is_null": False,
            "data_base64": payload,
        },
    )
    assert written.status_code == 200
    assert written.json()["size_bytes"] == len(b"new-blob-content")

    # прочитали то же самое
    read_back = client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "docs", "column": "payload", "key": {"id": 1}},
    )
    assert base64.b64decode(read_back.json()["data_base64"]) == b"new-blob-content"

    # запись NULL
    nulled = client.post(
        f"/api/connections/{conn_id}/blob/write",
        json={
            "table": "docs",
            "column": "payload",
            "key": {"id": 1},
            "is_null": True,
            "data_base64": "",
        },
    )
    assert nulled.status_code == 200
    assert nulled.json()["is_null"] is True

    check = client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "docs", "column": "payload", "key": {"id": 1}},
    )
    assert check.json()["is_null"] is True


def test_write_blob_cell_validation(client: TestClient) -> None:
    conn_id = client.connection_id
    # не BLOB-колонка
    not_blob = client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "docs", "column": "title", "key": {"id": 1}},
    )
    assert not_blob.status_code == 400
    assert not_blob.json()["error"]["code"] == "invalid_column"

    # строка не найдена
    missing = client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "docs", "column": "payload", "key": {"id": 999}},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "row_not_found"

    # некорректный base64
    bad_b64 = client.post(
        f"/api/connections/{conn_id}/blob/write",
        json={
            "table": "docs",
            "column": "payload",
            "key": {"id": 1},
            "is_null": False,
            "data_base64": "!!!not-base64!!!",
        },
    )
    assert bad_b64.status_code == 400
    assert bad_b64.json()["error"]["code"] == "value_validation"


def test_blob_size_limit_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Значение больше BLOB_MAX_BYTES отклоняется на чтении и записи."""
    target = tmp_path / "big.db"
    _prepare(target)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("BLOB_MAX_BYTES", "10")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/connections",
            json={"name": "big", "kind": "sqlite", "params": {"file_path": str(target)}},
        )
        assert created.status_code == 201
        conn_id = created.json()["id"]

        too_big = client_read_big(test_client, conn_id)
        assert too_big.status_code == 413
        assert too_big.json()["error"]["code"] == "blob_too_large"

        payload = base64.b64encode(b"0123456789abcdef").decode("ascii")
        write_big = test_client.post(
            f"/api/connections/{conn_id}/blob/write",
            json={
                "table": "docs",
                "column": "payload",
                "key": {"id": 1},
                "is_null": False,
                "data_base64": payload,
            },
        )
        assert write_big.status_code == 413
    get_settings.cache_clear()


def client_read_big(test_client: TestClient, conn_id: int):
    return test_client.post(
        f"/api/connections/{conn_id}/blob",
        json={"table": "docs", "column": "payload", "key": {"id": 1}},
    )
