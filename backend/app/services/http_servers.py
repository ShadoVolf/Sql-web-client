"""Серверы приложений (HTTP): скачивание zip-архивов файлов измерений,
распаковка и подключение их как источников данных (задача 17).

Переносит в веб-клиент способ работы файлового архива проекта Main
(``web/WEB-INF/src/ArchiveFiles.jsp``):

- таблица архива: ``files`` выбранной БД - колонки ID, Name, dater, Size,
  Machine, Path (как ``ArchiveData.getTable``); ссылка на скачивание -
  как в ArchiveFiles.jsp (``server_dyr + Path + "/" + Name``): файлы лежат
  на сервере приложений в zip-архивах (``CompressFile.addMask`` упаковывает
  файлы по маске имени - ``Files.getMask`` - имя до первой точки - в
  ``<маска>.zip``), поэтому имя в ссылке всегда приводится к ``.zip``, а без
  Path ссылка строится как ``<base_url>/Archive/<папка>/<маска>.zip`` - папка
  архива установки из таблицы ``machines`` по числовому Machine: колонка
  ``Dir``, а не Name (``programs.updateServerDir``: Dir -> ServerFileDirectory
  -> ``folderServer`` в CompressFile -> ``Path = //Archive//<Dir>``;
  Name из GetMachineByID - только подпись в колонке «Установка»);
- серверы приложений хранятся в служебной БД (таблица ``http_servers``),
  токен шифруется Fernet и не возвращается API;
- скачивание ограничено по размеру и свободному месту (как загрузка .mdb),
  скачанный zip распаковывается с защитой от zip-slip и zip-бомб;
- распакованные файлы подключаются как источники: .db/.sqlite - SQLite,
  .dbf/.mdt - DBF, .mdb/.accdb/.qcc/.run - Access (авто-регистрация
  подключений по образцу загрузки файлов);
- проверка наличия файла в выбранной БД: журнал ``saunders`` (File_ID,
  FileName) и метаданные ``files`` (Name, Archive), как поиск File_ID в
  Temperature_Measure (Analyze_Data).
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import decrypt_secret, encrypt_secret
from app.db.adapters.base import ConnectionAdapter
from app.db.adapters.dbf_adapter import DBF_FILE_EXTENSIONS
from app.db.adapters.mdb_adapter import MDB_FILE_EXTENSIONS
from app.db.adapters.sqlite import SQLITE_FOLDER_EXTENSIONS
from app.db.service_db import service_db_session
from app.services.connections import (
    create_connection,
    unique_connection_name,
)
from app.services.sql_dialect import (
    build_count_sql,
    build_select_sql,
    like_escape_clause,
    escape_like,
    placeholder,
    qualify_table,
    quote_ident,
)

# Таблицы БД по умолчанию (как в ArchiveFiles.jsp и Temperature_Measure)
DEFAULT_FILE_META_TABLE = "files"
DEFAULT_FILE_LOG_TABLE = "saunders"
# Таблица установок Main (machines: ID -> Name, как GetMachineByID)
DEFAULT_MACHINE_TABLE = "machines"
# Корень файлового архива на сервере приложений: CompressFile пишет
# Path = «//Archive//<сервер>» - префикс «Archive» постоянная часть ссылки
ARCHIVE_URL_ROOT = "Archive"

# Максимальное число записей в zip и каталоге распаковки
_MAX_ARCHIVE_ENTRIES = 2000
_DOWNLOAD_CHUNK = 1024 * 1024  # 1 MiB

# Кодирование кириллицы в ссылках скачивания (задача 22, баг-фикс 3):
# основное - UTF-8 percent-кодирование (RFC 3986; Tomcat 8+ по умолчанию
# декодирует URI как UTF-8, браузеры из адресной строки шлют UTF-8 -
# cp1251-байты UTF-8-сервер отвергает, баг-репорт: MES1 отвечал ошибкой
# на .../26-6580_%EF%EE%F1%EB%E52.zip), запасное - cp1251 (старые
# серверы Main: страницы charset=Windows-1251, старые браузеры)
_URL_ENCODING_PRIMARY = "utf-8"
_URL_ENCODING_FALLBACK = "cp1251"

# Расширения файлов, подключаемых как источники данных (задача 17)
_KIND_BY_EXTENSION: dict[str, str] = {}
for _ext in SQLITE_FOLDER_EXTENSIONS:
    _KIND_BY_EXTENSION[_ext] = "sqlite"
for _ext in DBF_FILE_EXTENSIONS:
    _KIND_BY_EXTENSION[_ext] = "dbf"
for _ext in MDB_FILE_EXTENSIONS:
    _KIND_BY_EXTENSION[_ext] = "mdb"


# --------------------------------------------------------------------------
# Хранилище серверов приложений
# --------------------------------------------------------------------------


@dataclass(slots=True)
class StoredHttpServer:
    """Сервер приложений без открытого токена."""

    id: int
    name: str
    base_url: str
    has_token: bool
    timeout_seconds: float
    created_at: str
    updated_at: str
    token: str = ""  # только для серверного кода (расшифрованный)


def _row_to_server(row: sqlite3.Row) -> StoredHttpServer:
    return StoredHttpServer(
        id=int(row["id"]),
        name=str(row["name"]),
        base_url=str(row["base_url"]),
        has_token=bool(row["encrypted_token"]),
        timeout_seconds=float(row["timeout_seconds"] or 10.0),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        token=decrypt_secret(str(row["encrypted_token"])) if row["encrypted_token"] else "",
    )


def _public_view(server: StoredHttpServer) -> dict[str, Any]:
    """Представление для ответа API: токен не возвращается."""
    return {
        "id": server.id,
        "name": server.name,
        "base_url": server.base_url,
        "has_token": server.has_token,
        "timeout_seconds": server.timeout_seconds,
        "created_at": server.created_at,
        "updated_at": server.updated_at,
    }


def _validate_base_url(base_url: str) -> str:
    """Проверяет адрес сервера: http/https и непустой хост."""
    checked = str(base_url or "").strip()
    parsed = urllib.parse.urlparse(checked)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AppError(
            code="invalid_http_server_url",
            message=(
                f"Некорректный адрес сервера: {checked or '(пусто)'}. "
                "Адрес должен начинаться с http:// или https:// и содержать хост"
            ),
            http_status=400,
        )
    return checked


def list_http_servers(db_path: Path | None = None) -> list[dict[str, Any]]:
    """Список серверов приложений (без токенов)."""
    with service_db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM http_servers ORDER BY id").fetchall()
    return [_public_view(_row_to_server(row)) for row in rows]


def get_http_server(server_id: int, db_path: Path | None = None) -> StoredHttpServer:
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM http_servers WHERE id = ?", (server_id,)).fetchone()
    if row is None:
        raise AppError(
            code="http_server_not_found",
            message=f"Сервер приложений id={server_id} не найден",
            http_status=404,
        )
    return _row_to_server(row)


def create_http_server(
    *,
    name: str,
    base_url: str,
    token: str = "",
    timeout_seconds: float = 10.0,
    db_path: Path | None = None,
) -> dict[str, Any]:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise AppError(
            code="invalid_http_server_name",
            message="Имя сервера приложений не может быть пустым",
            http_status=400,
        )
    clean_url = _validate_base_url(base_url)
    encrypted = encrypt_secret(token) if token else None
    try:
        with service_db_session(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO http_servers (name, base_url, encrypted_token, timeout_seconds) "
                "VALUES (?, ?, ?, ?)",
                (clean_name, clean_url, encrypted, float(timeout_seconds)),
            )
            server_id = int(cur.lastrowid or 0)
    except sqlite3.IntegrityError as exc:
        raise AppError(
            code="duplicate_http_server",
            message=f"Сервер приложений с именем '{clean_name}' уже существует",
            http_status=409,
        ) from exc
    return _public_view(get_http_server(server_id, db_path=db_path))


def update_http_server(
    server_id: int,
    *,
    name: str | None = None,
    base_url: str | None = None,
    token: str | None = None,
    timeout_seconds: float | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Изменение сервера; token=None - не менять, token='' - удалить."""
    with service_db_session(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM http_servers WHERE id = ?", (server_id,)
        ).fetchone()
        if existing is None:
            raise AppError(
                code="http_server_not_found",
                message=f"Сервер приложений id={server_id} не найден",
                http_status=404,
            )
        new_name = name.strip() if name is not None else str(existing["name"])
        if not new_name:
            raise AppError(
                code="invalid_http_server_name",
                message="Имя сервера приложений не может быть пустым",
                http_status=400,
            )
        new_url = _validate_base_url(base_url) if base_url is not None else str(existing["base_url"])
        if token is not None:
            new_encrypted = encrypt_secret(token) if token else None
        else:
            new_encrypted = existing["encrypted_token"]
        new_timeout = (
            float(timeout_seconds) if timeout_seconds is not None else float(existing["timeout_seconds"])
        )
        try:
            conn.execute(
                "UPDATE http_servers "
                "SET name = ?, base_url = ?, encrypted_token = ?, "
                "timeout_seconds = ?, updated_at = datetime('now') "
                "WHERE id = ?",
                (new_name, new_url, new_encrypted, new_timeout, server_id),
            )
        except sqlite3.IntegrityError as exc:
            raise AppError(
                code="duplicate_http_server",
                message=f"Сервер приложений с именем '{new_name}' уже существует",
                http_status=409,
            ) from exc
    return _public_view(get_http_server(server_id, db_path=db_path))


def delete_http_server(server_id: int, db_path: Path | None = None) -> dict[str, Any]:
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM http_servers WHERE id = ?", (server_id,)).fetchone()
        if row is None:
            raise AppError(
                code="http_server_not_found",
                message=f"Сервер приложений id={server_id} не найден",
                http_status=404,
            )
        conn.execute("DELETE FROM http_servers WHERE id = ?", (server_id,))
    stored = _row_to_server(row)
    return {"id": stored.id, "name": stored.name, "base_url": stored.base_url}


# --------------------------------------------------------------------------
# Проверка доступности и построение ссылок
# --------------------------------------------------------------------------


def check_http_availability(
    base_url: str,
    *,
    token: str = "",
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Проверка доступности сервера приложений (как alerts, задача 9).

    Доступность = любой HTTP-ответ (включая 4xx/5xx): GET на корень сервера
    может не существовать, важен сам факт ответа хоста.
    """
    checked_url = str(base_url or "").strip()
    base: dict[str, Any] = {"ok": False, "reachable": False, "status": None, "latency_ms": None}
    if not checked_url:
        return {**base, "error": "Адрес сервера не задан", "hint": "укажите URL сервера приложений"}
    try:
        _validate_base_url(checked_url)
    except AppError as exc:
        return {**base, "error": exc.message, "hint": "пример: http://192.168.1.10/Archives"}
    headers = {"User-Agent": "sql-web-client/http-server-check"}
    clean_token = str(token or "").strip()
    if clean_token:
        headers["Authorization"] = f"Bearer {clean_token}"
    request = urllib.request.Request(checked_url, headers=headers, method="GET")
    started = monotonic()
    try:
        with urllib.request.urlopen(request, timeout=max(1.0, timeout)) as response:
            try:
                response.read(256)
            except Exception:  # noqa: BLE001 - тело ответа не важно
                pass
            status = int(getattr(response, "status", None) or 200)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)  # HTTP-ответ есть - сервер доступен
        try:
            exc.read(256)
        except Exception:  # noqa: BLE001
            pass
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            return {
                **base,
                "error": f"Сервер не ответил за {timeout:g} с",
                "hint": "проверьте загрузку хоста или увеличьте таймаут",
            }
        return {
            **base,
            "error": f"Сервер недоступен (соединение не установлено): {reason}",
            "hint": "проверьте адрес и доступность хоста с сервера Sql-web-client",
        }
    except TimeoutError:
        return {
            **base,
            "error": f"Сервер не ответил за {timeout:g} с",
            "hint": "проверьте загрузку хоста или увеличьте таймаут",
        }
    latency_ms = int((monotonic() - started) * 1000)
    return {
        **base,
        "ok": True,
        "reachable": True,
        "status": status,
        "latency_ms": latency_ms,
        "detail": f"Сервер ответил HTTP {status} за {latency_ms} мс",
    }


def _machine_folder(machine: str, machine_info: dict[str, dict[str, str]] | None) -> str:
    """Папка архива установки по значению Machine: machines.Dir, не Name.

    В Main папка архива на сервере - директория машины ``machines.Dir``
    (programs.updateServerDir: «заменяет директорию файлов на сервере
    на назначенную именно этой машине» -> ServerFileDirectory ->
    CompressFile folderServer -> Path = «//Archive//<Dir>»), а Name
    (GetMachineByID) - только подпись в колонке «Установка».
    Поэтому: Dir, затем Name (когда Dir нет - базы без Dir), затем
    нечисловое значение Machine - само имя папки; числовой Machine без
    machines - папку не угадать (пустая строка).
    """
    raw = str(machine or "").strip()
    if not raw:
        return ""
    info = (machine_info or {}).get(raw.casefold()) or {}
    for value in (info.get("dir"), info.get("name")):
        folder = str(value or "").strip()
        if folder:
            return folder
    return "" if raw.isdigit() else raw


def _load_machine_info(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
) -> dict[str, dict[str, str]]:
    """ID -> {name, dir} из таблицы machines (как Main).

    Name - имя установки для колонки «Установка» (GetMachineByID),
    Dir - папка архива на сервере приложений (updateServerDir /
    CompressFile: Path = «//Archive//<Dir>», Dir не Name: Name =
    «W2200(72739)», Dir = «W2200»). Ключи - строковые ID без учета
    регистра. Таблицы machines нет в базе (или нет ID/Name/Dir) -
    пустое соответствие, не ошибка: ссылки строятся без папки установки.
    """
    resolved = _resolve_table(adapter, DEFAULT_MACHINE_TABLE, database)
    if resolved is None:
        return {}
    try:
        columns = {
            c.name.casefold(): c.name
            for c in adapter.list_columns(resolved, database=database)
        }
        id_col = _pick(columns, "ID", "Machine_ID")
        name_col = _pick(columns, "Name", "Machine")
        dir_col = _pick(columns, "Dir", "Directory", "Server_Dir", "Server_Directory")
        if not id_col or not (name_col or dir_col):
            return {}
        qualified = qualify_table(kind, resolved, database=database)
        select_cols = [col for col in (id_col, name_col, dir_col) if col]
        result = adapter.select(
            f"SELECT {', '.join(quote_ident(kind, col) for col in select_cols)} "
            f"FROM {qualified}"
        )
    except Exception:  # noqa: BLE001 - без machines ссылки строятся без папки
        return {}
    mapping: dict[str, dict[str, str]] = {}
    for row in result.rows[:2000]:
        key = str(row[0]).strip().casefold()
        if not key:
            continue
        name = "" if name_col is None else str(row[select_cols.index(name_col)] or "").strip()
        folder = "" if dir_col is None else str(row[select_cols.index(dir_col)] or "").strip()
        if name or folder:
            mapping[key] = {"name": name, "dir": folder}
    return mapping


# Символы, которые браузер не кодирует в сегменте пути (RFC 3986:
# unreserved + sub-delims + «:» и «@») - скобки в именах папок
# («W2200(72739)») и дефисы остаются как есть, без %28%29
_URL_SEGMENT_SAFE = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    "-._~!$&'()*+,;=:@"
)


def _quote_path_segment(segment: str, encoding: str = _URL_ENCODING_PRIMARY) -> str:
    """Кодирует сегмент ссылки в UTF-8 percent-кодировании (RFC 3986).

    Современные серверы и браузеры кодируют не-ASCII символы байтами
    UTF-8 (Tomcat 8+ по умолчанию декодирует URI как UTF-8, адресная
    строка браузера шлет UTF-8): после -> %D0%BF%D0%BE%D1%81%D0%BB%D0%B5.
    Баг-фикс 3 задачи 22: прежде кириллица кодировалась байтами cp1251
    «как браузер на странице Main» (после -> %EF%EE%F1%EB%E5), но
    UTF-8-сервер отвергает такие байты как невалидную последовательность
    (HTTP 400/404) - в баг-репорте сервер MES1 давал ошибку на
    http://MES1:8080/Archive/W5250_72706/26-6580_%EF%EE%F1%EB%E52.zip.
    Для старых серверов Main остался запасной вариант
    ``encoding="cp1251"`` (страницы в Windows-1251, старые браузеры).
    Символы вне выбранной кодировки кодируются UTF-8.
    ASCII sub-delims (скобки и др.) не кодируются вовсе.
    """
    encoded: list[str] = []
    for char in str(segment or ""):
        if char in _URL_SEGMENT_SAFE:
            encoded.append(char)
            continue
        try:
            raw = char.encode(encoding)
        except UnicodeEncodeError:
            raw = char.encode("utf-8")
        encoded.extend(f"%{byte:02X}" for byte in raw)
    return "".join(encoded)


def build_download_url(
    base_url: str,
    path: str,
    name: str,
    machine: str = "",
    machines: dict[str, dict[str, str]] | None = None,
    encoding: str = _URL_ENCODING_PRIMARY,
) -> str:
    """Ссылка на файл архива: <base_url>/[Archive/<Dir>/]<маска>.zip.

    Как в Main (ArchiveFiles.jsp): server_dyr + Path + "/" + Name, где
    Path пишется в archive_files двойными слэшами («//Archive//<Dir>»
    в CompressFile.WriteToArchiveTable), а роль server_dyr играет base_url
    сервера приложений. Файлы лежат на сервере в zip-архивах:
    CompressFile.addMask упаковывает файлы по маске имени (Files.getMask -
    имя до первой точки) в «<маска>.zip», поэтому имя в ссылке всегда
    приводится к zip: 151226ch2.mdb -> 151226ch2.zip (таблица files Main
    хранит исходное имя, archive_files - уже .zip; .zip не меняется).

    Папка архива:
    - Path из строки БД (archive_files: «//Archive//Saunders1»):
      нормализуется - обратные слэши приводятся к прямым (браузер в
      ссылках Main трактует их так же), пустые сегменты убираются;
    - без Path (таблица files Main: колонки Path нет) -
      «Archive/<Dir>»: папка = machines.Dir по числовому Machine
      (updateServerDir -> CompressFile folderServer -> Path =
      «//Archive//<Dir>»); Dir не Name: Name = «W2200(72739)» -
      подпись в колонке «Установка» (GetMachineByID), Dir = «W2200» -
      папка на сервере; числовой Machine без machines - только
      корень «Archive».

    Кодирование сегментов - UTF-8 percent-кодирование (RFC 3986),
    encoding="utf-8" по умолчанию: серверы и браузеры шлют кириллицу
    байтами UTF-8 (Tomcat 8+ декодирует URI как UTF-8):
    26-6580_после2.zip -> 26-6580_%D0%BF%D0%BE%D1%81%D0%BB%D0%B52.zip.
    encoding="cp1251" - запасной вариант для старых серверов Main
    (страницы в Windows-1251, старые браузеры): кириллица байтами
    cp1251 (26-6580_после2.zip -> 26-6580_%EF%EE%F1%EB%E52.zip);
    ASCII sub-delims (скобки и др.) не кодируются вовсе.
    Примеры: base_url=http://mes1:8080,
    Path=//Archive//Saunders1, Name=261225_L.zip ->
    http://mes1:8080/Archive/Saunders1/261225_L.zip;
    без Path, Machine=2 (machines: Dir=W2200), Name=141226-2ch1.mdb
    -> http://mes1:8080/Archive/W2200/141226-2ch1.zip.
    """
    base = str(base_url or "").strip().rstrip("/")
    raw_name = str(name or "").strip()
    if not raw_name:
        raise AppError(
            code="invalid_file_name",
            message="Имя файла не может быть пустым",
            http_status=400,
        )
    # zip-имя: Files.getMask (имя до первой точки) + ".zip" - так файлы
    # физически лежат на сервере приложений (CompressFile.addMask)
    if raw_name.casefold().endswith(".zip"):
        zip_name = raw_name
    else:
        mask = raw_name.split(".", 1)[0].strip()
        zip_name = f"{mask or raw_name}.zip"
    # Path в БД бывает «//Archive//<Dir>» (CompressFile) или с обратными
    # слэшами - нормализуем к одиночным прямым разделителям; без Path
    # восстанавливаем «Archive/<папка из machines.Dir>»
    clean_path = str(path or "").strip().replace("\\", "/").strip("/")
    if not clean_path:
        folder = _machine_folder(machine, machines)
        clean_path = "/".join(part for part in (ARCHIVE_URL_ROOT, folder) if part)
    segments = [_quote_path_segment(seg, encoding) for seg in clean_path.split("/") if seg]
    clean_name = _quote_path_segment(zip_name, encoding)
    parts = [base, *segments, clean_name]
    return "/".join(part for part in parts if part)


# --------------------------------------------------------------------------
# Список файлов из таблицы Files выбранной БД
# --------------------------------------------------------------------------


def _resolve_table(
    adapter: ConnectionAdapter,
    table: str,
    database: str | None,
) -> str | None:
    """Каноническое имя таблицы (без учета регистра) или None."""
    wanted = (table or "").strip()
    if not wanted:
        return None
    try:
        listed = adapter.list_tables(database=database)
    except Exception:  # noqa: BLE001 - у файловых источников своя ошибка
        return None
    folded = wanted.casefold()
    for item in listed:
        if item.name.casefold() == folded and (item.table_type or "table") == "table":
            return item.name
    return None


def _pick(columns: dict[str, str], *candidates: str) -> str | None:
    """Первая существующая колонка из кандидатов (без учета регистра)."""
    for candidate in candidates:
        found = columns.get(candidate.casefold())
        if found:
            return found
    return None


def list_db_files(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    file_meta_table: str = DEFAULT_FILE_META_TABLE,
    search: str = "",
    page: int = 1,
    page_size: int = 50,
    sort: str = "id",
    sort_order: str = "desc",
    base_url: str = "",
) -> dict[str, Any]:
    """Список файлов из таблицы Files выбранной БД - как таблица ArchiveFiles.jsp.

    Колонки подбираются по факту (ID, Name, dater/Date, Size, Machine/
    Machine_Type, Path, Archive): состав таблицы отличается в разных БД.
    """
    resolved = _resolve_table(adapter, file_meta_table, database)
    if resolved is None:
        raise AppError(
            code="http_files_table_missing",
            message=f"Таблица файлов '{file_meta_table}' не найдена в базе",
            http_status=404,
        )
    columns = {c.name.casefold(): c.name for c in adapter.list_columns(resolved, database=database)}
    id_col = _pick(columns, "ID", "File_ID")
    name_col = _pick(columns, "Name", "FileName", "File_Name")
    date_col = _pick(columns, "dater", "Date", "Date_Change", "Changed", "Updated")
    size_col = _pick(columns, "Size")
    machine_col = _pick(columns, "Machine", "Machine_Type", "M_Type")
    path_col = _pick(columns, "Path")
    archive_col = _pick(columns, "Archive")
    if not name_col:
        raise AppError(
            code="http_files_column_missing",
            message=f"В таблице '{resolved}' нет колонки 'Name' с именем файла",
            http_status=400,
        )

    # Сортировка по whitelisted логическим колонкам (как select «Сортировка»
    # в ArchiveFiles.jsp: N, Название, Дата изменения, Установка, Размер)
    sort_columns = {
        "id": id_col,
        "name": name_col,
        "date": date_col,
        "machine": machine_col,
        "size": size_col,
        "path": path_col,
    }
    order_col = sort_columns.get(sort, id_col) or id_col or name_col
    # Машины из machines: Name - имя для колонки «Установка»
    # (GetMachineByID), Dir - папка архива в ссылках без Path
    machines: dict[str, dict[str, str]] = {}
    if machine_col is not None:
        machines = _load_machine_info(adapter, kind=kind, database=database)
    where_parts: list[str] = []
    where_params: list[Any] = []
    if search.strip() and name_col:
        ph = placeholder(kind)
        where_parts.append(
            f"{quote_ident(kind, name_col)} LIKE {ph} {like_escape_clause(kind)}"
        )
        where_params.append(f"%{escape_like(search.strip())}%")
    qualified = qualify_table(kind, resolved, database=database)
    count_stmt = build_count_sql(kind, qualified, where_parts, where_params)
    total = int(adapter.select(count_stmt.sql, count_stmt.params or None).rows[0][0])
    select_stmt = build_select_sql(
        kind,
        qualified,
        [col for col in (id_col, name_col, date_col, size_col, machine_col, path_col, archive_col) if col],
        where_parts,
        where_params,
        [(order_col, sort_order)],
        limit=max(1, page_size),
        offset=max(0, (max(1, page) - 1) * max(1, page_size)),
    )
    result = adapter.select(select_stmt.sql, select_stmt.params or None)
    names = result.columns or []
    index = {name.casefold(): i for i, name in enumerate(names)}

    def cell(row: tuple, wanted: str | None) -> Any:
        if not wanted:
            return None
        pos = index.get(wanted.casefold())
        return row[pos] if pos is not None and pos < len(row) else None

    items: list[dict[str, Any]] = []
    for row in result.rows:
        file_name = str(cell(row, name_col) or "")
        file_path = str(cell(row, path_col) or "") if path_col else ""
        date_value = cell(row, date_col) if date_col else None
        size_value = cell(row, size_col) if size_col else None
        machine_value = cell(row, machine_col) if machine_col else None
        size_kb: float | None = None
        if size_value is not None:
            try:
                size_kb = round(float(size_value) / 1024, 1)
            except (TypeError, ValueError):
                size_kb = None
        # Установка (Machine) и дата изменения бывают числовыми в БД
        # (MSSQL: Machine INTEGER = 8), а HttpFileItem ждет строку (задача 21):
        # приводим на месте, None не трогаем - как Name и Path
        machine_raw = "" if machine_value is None else str(machine_value).strip()
        # Имя установки для колонки «Установка»: machines.ID -> Name (как
        # GetMachineByID в ArchiveFiles.jsp); нечисловое Machine - уже имя.
        # Папку архива в ссылке это НЕ определяет - папка из machines.Dir
        machine_info = machines.get(machine_raw.casefold()) or {}
        machine_name = (
            str(machine_info.get("name") or "").strip()
            or ("" if machine_raw.isdigit() else machine_raw)
        )
        items.append(
            {
                "file_id": None if id_col is None else cell(row, id_col),
                "name": file_name,
                "path": file_path,
                "date": None if date_value is None else str(date_value),
                "size": size_value,
                "size_kb": size_kb,
                "machine": None if machine_value is None else str(machine_value),
                "machine_name": machine_name or None,
                "archive": cell(row, archive_col) if archive_col else None,
                "download_url": (
                    build_download_url(
                        base_url,
                        file_path,
                        file_name,
                        machine=machine_raw,
                        machines=machines,
                    )
                    if base_url
                    else ""
                ),
            }
        )
    return {
        "items": items,
        "total": total,
        "page": max(1, page),
        "page_size": max(1, page_size),
        "file_meta_table": resolved,
    }


# --------------------------------------------------------------------------
# Проверка наличия файла в выбранной БД
# --------------------------------------------------------------------------


def check_file_in_db(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    name: str = "",
    file_id: Any = None,
    file_log_table: str = DEFAULT_FILE_LOG_TABLE,
    file_meta_table: str = DEFAULT_FILE_META_TABLE,
) -> dict[str, Any]:
    """Есть ли файл в выбранной БД: журнал saunders + метаданные files.

    Поиск по имени файла (FileName/Name) и номеру (File_ID/ID), как поиск
    файла в Analyze_Data (Temperature_Measure). Таблицы, которых нет в базе,
    пропускаются; отсутствующие таблицы - не ошибка, итог «не найден».
    """
    clean_name = str(name or "").strip()
    normalized_id = _normalize_file_id(file_id)
    if not clean_name and normalized_id is None:
        raise AppError(
            code="http_files_check_empty",
            message="Для проверки задайте имя файла или его номер (File_ID)",
            http_status=400,
        )
    ph = placeholder(kind)
    file_log_rows: list[dict[str, Any]] = []
    file_meta_row: dict[str, Any] | None = None

    log_resolved = _resolve_table(adapter, file_log_table, database)
    if log_resolved:
        log_columns = {
            c.name.casefold(): c.name for c in adapter.list_columns(log_resolved, database=database)
        }
        log_id_col = _pick(log_columns, "File_ID", "ID")
        log_name_col = _pick(log_columns, "FileName", "Name")
        log_date_col = _pick(log_columns, "Date")
        log_machine_col = _pick(log_columns, "Machine")
        log_archive_col = _pick(log_columns, "Archive")
        select_cols = [
            col
            for col in (log_id_col, log_name_col, log_date_col, log_machine_col, log_archive_col)
            if col
        ]
        where_parts: list[str] = []
        where_params: list[Any] = []
        if clean_name and log_name_col:
            where_parts.append(f"{quote_ident(kind, log_name_col)} = {ph}")
            where_params.append(clean_name)
        if normalized_id is not None and log_id_col:
            where_parts.append(f"{quote_ident(kind, log_id_col)} = {ph}")
            where_params.append(normalized_id)
        if where_parts:
            sql = (
                f"SELECT {', '.join(quote_ident(kind, col) for col in select_cols)} "
                f"FROM {qualify_table(kind, log_resolved, database=database)} "
                f"WHERE {' OR '.join(where_parts)}"
            )
            result = adapter.select(sql, where_params)
            names = result.columns or select_cols
            index = {n.casefold(): i for i, n in enumerate(names)}

            def cell(row: tuple, wanted: str | None) -> Any:
                if not wanted:
                    return None
                pos = index.get(wanted.casefold())
                return row[pos] if pos is not None and pos < len(row) else None

            for row in result.rows[:20]:
                file_log_rows.append(
                    {
                        "file_id": cell(row, log_id_col),
                        "name": cell(row, log_name_col),
                        "date": cell(row, log_date_col),
                        "machine": cell(row, log_machine_col),
                        "archive": cell(row, log_archive_col),
                    }
                )

    meta_resolved = _resolve_table(adapter, file_meta_table, database)
    if meta_resolved:
        meta_columns = {
            c.name.casefold(): c.name for c in adapter.list_columns(meta_resolved, database=database)
        }
        meta_id_col = _pick(meta_columns, "ID", "File_ID")
        meta_name_col = _pick(meta_columns, "Name", "FileName")
        meta_archive_col = _pick(meta_columns, "Archive")
        meta_machine_col = _pick(meta_columns, "Machine", "Machine_Type")
        select_cols = [
            col for col in (meta_id_col, meta_name_col, meta_machine_col, meta_archive_col) if col
        ]
        where_parts = []
        where_params = []
        if clean_name and meta_name_col:
            where_parts.append(f"{quote_ident(kind, meta_name_col)} = {ph}")
            where_params.append(clean_name)
        if normalized_id is not None and meta_id_col:
            where_parts.append(f"{quote_ident(kind, meta_id_col)} = {ph}")
            where_params.append(normalized_id)
        if where_parts:
            sql = (
                f"SELECT {', '.join(quote_ident(kind, col) for col in select_cols)} "
                f"FROM {qualify_table(kind, meta_resolved, database=database)} "
                f"WHERE {' OR '.join(where_parts)}"
            )
            result = adapter.select(sql, where_params)
            if result.rows:
                names = result.columns or select_cols
                index = {n.casefold(): i for i, n in enumerate(names)}

                def cell_meta(row: tuple, wanted: str | None) -> Any:
                    if not wanted:
                        return None
                    pos = index.get(wanted.casefold())
                    return row[pos] if pos is not None and pos < len(row) else None

                row = result.rows[0]
                file_meta_row = {
                    "id": cell_meta(row, meta_id_col),
                    "name": cell_meta(row, meta_name_col),
                    "machine": cell_meta(row, meta_machine_col),
                    "archive": cell_meta(row, meta_archive_col),
                }

    in_log = bool(file_log_rows)
    in_meta = file_meta_row is not None
    if in_log and in_meta:
        detail = f"Файл найден в выбранной БД: журнал {file_log_table} и таблица {file_meta_table}"
    elif in_log:
        detail = f"Файл найден в журнале {file_log_table} выбранной БД"
    elif in_meta:
        detail = f"Файл найден в таблице {file_meta_table} выбранной БД"
    else:
        detail = (
            f"Файл не найден в выбранной БД (проверены {file_log_table} и {file_meta_table})"
            if log_resolved or meta_resolved
            else f"В выбранной БД нет таблиц {file_log_table} и {file_meta_table}"
        )
    return {
        "exists": in_log or in_meta,
        "in_file_log": in_log,
        "in_file_meta": in_meta,
        "file_log_rows": file_log_rows,
        "file_meta_row": file_meta_row,
        "detail": detail,
    }


def _normalize_file_id(value: Any) -> Any:
    if value is None or value == "":
        return None
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    return text


# --------------------------------------------------------------------------
# Скачивание архива, распаковка, подключение источников
# --------------------------------------------------------------------------


def ensure_downloads_dir() -> Path:
    """Создает и возвращает каталог для скачиваемых архивов."""
    downloads_dir = get_settings().downloads_dir
    downloads_dir.mkdir(parents=True, exist_ok=True)
    return downloads_dir


def get_http_download_limits() -> dict[str, Any]:
    """Лимиты скачивания и свободное место (как лимиты загрузки .mdb)."""
    settings = get_settings()
    downloads_dir = ensure_downloads_dir()
    free_bytes = shutil.disk_usage(downloads_dir).free
    return {
        "downloads_dir": str(downloads_dir),
        "max_download_mb": settings.http_download_max_mb,
        "min_free_space_mb": settings.http_download_min_free_space_mb,
        "max_extract_mb": settings.http_extract_max_mb,
        "free_space_mb": round(free_bytes / (1024 * 1024), 2),
    }


def download_archive_file(
    server: StoredHttpServer,
    *,
    path: str,
    name: str,
    machine: str = "",
    machines: dict[str, dict[str, str]] | None = None,
) -> tuple[Path, int, str]:
    """Скачивает zip-архив с сервера приложений в downloads_dir.

    Возвращает (локальный путь, размер в байтах, итоговый URL). Ссылка
    строится с папкой архива из machines.Dir (без Path); кириллица
    кодируется UTF-8 percent-кодированием (RFC 3986; Tomcat 8+ по
    умолчанию декодирует URI как UTF-8 - баг-фикс 3 задачи 22).
    При отказе сервера - HTTP-ошибка или страница ошибки с кодом 200
    (ловится по zip-подписи PK) - «Скачать и подключить» пробует
    запасной вариант с cp1251 (старые серверы Main: страницы в
    Windows-1251, старые браузеры). Итоговый URL - тот, по которому
    файл реально скачался корректным zip-архивом.

    Лимиты - как у загрузки .mdb: максимальный размер, резерв свободного
    места, атомарная запись через временный файл. Локальный файл всегда
    получает расширение .zip - по ссылке скачивается zip-архив файла
    измерений (CompressFile.addMask в Main), исходное расширение
    (например .mdb) остается у файла внутри архива.
    """
    settings = get_settings()
    # варианты ссылки - одна и та же папка и имя, кириллица в UTF-8
    # (основная: RFC 3986, Tomcat 8+) и cp1251 (запасная: старые серверы
    # Main в Windows-1251); для ASCII-имен варианты совпадают - один
    candidates: list[str] = []
    for encoding in (_URL_ENCODING_PRIMARY, _URL_ENCODING_FALLBACK):
        candidate = build_download_url(
            server.base_url,
            path,
            name,
            machine=machine,
            machines=machines,
            encoding=encoding,
        )
        if candidate not in candidates:
            candidates.append(candidate)
    url = candidates[0]
    downloads_dir = ensure_downloads_dir()
    max_bytes = max(1, settings.http_download_max_mb) * 1024 * 1024
    min_free_bytes = max(0, settings.http_download_min_free_space_mb) * 1024 * 1024

    free_before = shutil.disk_usage(downloads_dir).free
    if free_before < min_free_bytes:
        raise AppError(
            code="insufficient_disk_space",
            message=(
                "Недостаточно свободного места на диске "
                f"(резерв минимум {settings.http_download_min_free_space_mb} МБ)"
            ),
            http_status=507,
            details={"free_bytes": free_before, "min_free_space_mb": settings.http_download_min_free_space_mb},
        )

    headers = {"User-Agent": "sql-web-client/archive-download"}
    if server.token:
        headers["Authorization"] = f"Bearer {server.token}"
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(name).stem).strip("._") or "archive"
    # локальное имя - всегда .zip: по ссылке лежит zip-архив файла
    target_name = f"{safe_stem}_{uuid.uuid4().hex[:8]}.zip"
    temp_path = downloads_dir / f".tmp_{target_name}"
    final_path = downloads_dir / target_name

    def _fetch_to_temp(request_url: str) -> int:
        request = urllib.request.Request(request_url, headers=headers, method="GET")
        with urllib.request.urlopen(
            request, timeout=max(1.0, server.timeout_seconds)
        ) as response:
            status = int(getattr(response, "status", None) or 200)
            if status >= 400:
                raise AppError(
                    code="http_download_failed",
                    message=f"Сервер приложений ответил HTTP {status} на запрос {request_url}",
                    http_status=502,
                )
            written_bytes = 0
            with temp_path.open("wb") as out:
                while True:
                    chunk = response.read(_DOWNLOAD_CHUNK)
                    if not chunk:
                        break
                    written_bytes += len(chunk)
                    if written_bytes > max_bytes:
                        raise AppError(
                            code="file_too_large",
                            message=(
                                "Размер архива превышает лимит "
                                f"{settings.http_download_max_mb} МБ"
                            ),
                            http_status=413,
                            details={
                                "max_download_mb": settings.http_download_max_mb,
                                "size_bytes": written_bytes,
                            },
                        )
                    out.write(chunk)
        return written_bytes

    # zip всегда начинается с подписи локального заголовка (PK\x03\x04),
    # пустого архива (PK\x05\x06) или spanned-архива (PK\x07\x08);
    # страница ошибки JSP/Tomcat при HTTP 200 подписи не имеет
    def _is_zip_payload() -> bool:
        with temp_path.open("rb") as handle:
            return handle.read(4) in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

    # в сообщениях об отказе поясняем, что кириллица имени пробована
    # в двух кодировках (для ASCII-имен вариант всегда один)
    encodings_note = (
        " - кириллица имени пробована в UTF-8 и Windows-1251"
        if len(candidates) > 1
        else ""
    )

    written = 0
    try:
        # пробуем варианты по очереди: UTF-8 -> cp1251. HTTP-отказ (сервер
        # UTF-8 отверг cp1251-байты или наоборот) или «не zip» при HTTP 200
        # (страница ошибки вместо архива) - следующий вариант
        downloaded = False
        failure = "http"  # http | empty | not_zip - по последней попытке
        last_http_error: urllib.error.HTTPError | None = None
        for candidate in candidates:
            url = candidate
            temp_path.unlink(missing_ok=True)
            try:
                written = _fetch_to_temp(candidate)
            except urllib.error.HTTPError as exc:
                last_http_error = exc
                failure = "http"
                continue
            if written == 0:
                failure = "empty"
                continue
            if not _is_zip_payload():
                failure = "not_zip"
                continue
            downloaded = True
            break
        if not downloaded:
            if failure == "http":
                assert last_http_error is not None
                raise last_http_error  # -> общий HTTP-обработчик ниже
            if failure == "empty":
                raise AppError(
                    code="http_download_empty",
                    message=(
                        f"Сервер приложений вернул пустой файл: {url}"
                        f"{encodings_note}"
                    ),
                    http_status=502,
                )
            raise AppError(
                code="invalid_zip_archive",
                message=(
                    f"Скачанное не является zip-архивом: {url} - сервер "
                    f"вернул страницу ошибки или не-архив{encodings_note}"
                ),
                http_status=400,
            )
        free_after = shutil.disk_usage(downloads_dir).free
        if free_after < min_free_bytes:
            raise AppError(
                code="insufficient_disk_space",
                message=(
                    "Недостаточно свободного места на диске после скачивания "
                    f"(резерв {settings.http_download_min_free_space_mb} МБ)"
                ),
                http_status=507,
                details={
                    "free_bytes": free_after,
                    "min_free_space_mb": settings.http_download_min_free_space_mb,
                },
            )
        temp_path.replace(final_path)
    except urllib.error.HTTPError as exc:
        temp_path.unlink(missing_ok=True)
        raise AppError(
            code="http_download_failed",
            message=(
                f"Сервер приложений ответил HTTP {exc.code} на запрос {url}"
                f"{encodings_note}"
            ),
            http_status=502,
        ) from exc
    except urllib.error.URLError as exc:
        temp_path.unlink(missing_ok=True)
        reason = getattr(exc, "reason", exc)
        raise AppError(
            code="http_download_unreachable",
            message=f"Не удалось скачать {url}: {reason}",
            http_status=502,
        ) from exc
    except Exception:
        temp_path.unlink(missing_ok=True)
        final_path.unlink(missing_ok=True)
        raise
    return final_path, written, url


def extract_zip_archive(
    zip_path: Path,
    *,
    target_dir: Path | None = None,
) -> tuple[Path, list[Path]]:
    """Безопасно распаковывает zip-архив.

    Защита: пути внутри архива не могут выйти за target_dir (zip-slip),
    суммарный размер распакованных файлов и число записей ограничены
    (zip-бомба). Возвращает (каталог распаковки, список файлов).
    """
    settings = get_settings()
    max_extract_bytes = max(1, settings.http_extract_max_mb) * 1024 * 1024
    if target_dir is None:
        target_dir = zip_path.parent / f"{zip_path.stem}_extracted"
    target_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    total_size = 0
    if not zipfile.is_zipfile(zip_path):
        raise AppError(
            code="invalid_zip_archive",
            message=f"Файл не является zip-архивом: {zip_path.name}",
            http_status=400,
        )
    with zipfile.ZipFile(zip_path) as archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        if len(infos) > _MAX_ARCHIVE_ENTRIES:
            raise AppError(
                code="zip_too_many_entries",
                message=f"В архиве больше {_MAX_ARCHIVE_ENTRIES} файлов",
                http_status=400,
            )
        for info in infos:
            total_size += info.file_size
            if total_size > max_extract_bytes:
                raise AppError(
                    code="zip_too_large",
                    message=(
                        "Суммарный размер файлов в архиве превышает лимит "
                        f"{settings.http_extract_max_mb} МБ"
                    ),
                    http_status=413,
                )
        root = target_dir.resolve()
        for info in infos:
            # zip-slip: абсолютные пути и ../.. внутри архива запрещены
            candidate = (target_dir / info.filename).resolve()
            try:
                candidate.relative_to(root)
            except ValueError as exc:
                raise AppError(
                    code="zip_unsafe_path",
                    message=f"Небезопасный путь в архиве: {info.filename}",
                    http_status=400,
                ) from exc
            candidate.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, candidate.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(candidate)
    if not extracted:
        raise AppError(
            code="zip_empty_archive",
            message="В архиве нет файлов",
            http_status=400,
        )
    return target_dir, extracted


def register_extracted_sources(
    extracted: list[Path],
    *,
    original_filename: str,
    source_url: str = "",
) -> list[dict[str, Any]]:
    """Подключает распакованные файлы как источники данных.

    Поддерживаемые типы определяются по расширению: .db/.sqlite/.sqlite3/
    .db3 - SQLite, .dbf/.mdt - DBF (кодировка cp866), .mdb/.accdb/.qcc/.run
    - Access. Имена подключений дедуплицируются (base, base (2), ...);
    ошибка одного файла не останавливает остальные (итог - по каждому файлу).
    """
    results: list[dict[str, Any]] = []
    for item in extracted:
        if not item.is_file():
            continue
        kind = _KIND_BY_EXTENSION.get(item.suffix.lower())
        entry: dict[str, Any] = {
            "filename": item.name,
            "kind": kind or item.suffix.lower() or "unknown",
            "size_bytes": item.stat().st_size,
            "connection_id": None,
            "connection_name": None,
            "error": None,
        }
        if kind is None:
            entry["error"] = "Тип файла не поддерживается как источник данных"
            results.append(entry)
            continue
        try:
            params: dict[str, Any] = {
                "file_path": str(item),
                "original_filename": original_filename,
                "size_bytes": entry["size_bytes"],
            }
            if source_url:
                params["source_url"] = source_url
            if kind == "dbf":
                params["encoding"] = "cp866"
            stored = create_connection(
                name=unique_connection_name(item.stem or item.name),
                kind=kind,
                params=params,
                read_only=True,
            )
            entry["connection_id"] = stored.id
            entry["connection_name"] = stored.name
        except AppError as exc:
            entry["error"] = exc.message
        except Exception as exc:  # noqa: BLE001 - итог по каждому файлу
            entry["error"] = f"Не удалось создать подключение: {exc}"
        results.append(entry)
    return results


def download_and_register(
    server: StoredHttpServer,
    *,
    name: str,
    path: str = "",
    file_id: Any = None,
    machine: str = "",
    adapter: ConnectionAdapter | None = None,
    kind: str | None = None,
    database: str | None = None,
    file_log_table: str = DEFAULT_FILE_LOG_TABLE,
    file_meta_table: str = DEFAULT_FILE_META_TABLE,
    connect: bool = True,
) -> dict[str, Any]:
    """Полный цикл задачи 17: скачать архив, распаковать, подключить, проверить БД.

    Проверка наличия файла в выбранной БД выполняется до скачивания (по
    адаптеру, если он передан) и попадает в итог - пользователь видит,
    был ли файл уже загружен в БД. Ссылка строится как в списке файлов:
    без Path - <base_url>/Archive/<Dir>/<маска>.zip, папка архива -
    machines.Dir по числовому Machine (updateServerDir -> CompressFile:
    Name = «W2200(72739)» - подпись, Dir = «W2200» - папка на сервере;
    файл 141226-2ch1.mdb лежит в /Archive/W2200/141226-2ch1.zip).
    """
    started = monotonic()
    machines: dict[str, dict[str, str]] | None = None
    if adapter is not None and kind is not None:
        machines = _load_machine_info(adapter, kind=kind, database=database)
    zip_path, size_bytes, url = download_archive_file(
        server,
        path=path,
        name=name,
        machine=machine,
        machines=machines,
    )
    db_check: dict[str, Any] | None = None
    if adapter is not None and kind is not None:
        db_check = check_file_in_db(
            adapter,
            kind=kind,
            database=database,
            name=name,
            file_id=file_id,
            file_log_table=file_log_table,
            file_meta_table=file_meta_table,
        )
    extracted_entries: list[dict[str, Any]] = []
    connections_created = 0
    extract_dir: Path | None = None
    if connect:
        extract_dir, extracted_files = extract_zip_archive(zip_path)
        extracted_entries = register_extracted_sources(
            extracted_files,
            original_filename=name,
            source_url=url,
        )
        connections_created = sum(1 for entry in extracted_entries if entry["connection_id"])
    return {
        "server_id": server.id,
        "url": url,
        "filename": name,
        "file_path": str(zip_path),
        "size_bytes": size_bytes,
        "duration_ms": int((monotonic() - started) * 1000),
        "extracted": extracted_entries,
        "connections_created": connections_created,
        "db_check": db_check,
        "extract_dir": str(extract_dir) if extract_dir is not None else None,
    }
