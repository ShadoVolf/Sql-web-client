"""Мост «файл <-> БД»: запись открытого файла в MySQL и обратное
преобразование таблицы БД в файл (Этап 18).

Логика повторяет серверные паттерны Main/servlets/SyncFiles (MdtWrite,
WriteRunsFiles, Files.dbWrite): чтение источника пакетами, запись в
таблицу-приемник в одной транзакции с откатом при сбое, строка в журнал
о каждом прогоне и лог каждой перенесенной строки. Живой лог идет в
LIVE_LOG_STORE + ws_events (события ``bridge_log``), как у синхронизации.

Направления:
- file_to_db: открытый файл (dbf-подключение: .dbf/.mdt или staging SQLite
  из загруженного файла) -> таблица MySQL. Автосоздание таблицы по колонкам
  источника, режимы replace/append.
- db_to_file: таблица MySQL -> новый .dbf файл на сервере (каталог
  bridge_dir) + автоматическое dbf-подключение к нему, чтобы файл сразу
  был «открыт» в приложении.

Живой лог и журнал прогонов имеют очистку: буфер - DELETE /live-logs,
журнал - DELETE /runs (выполняющиеся прогоны сохраняются).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from time import monotonic
from typing import Any

import dbf

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.service_db import service_db_session
from app.services.audit import log_operation
from app.services.connections import (
    create_connection,
    get_connection,
    get_connection_config,
    list_connections,
)
from app.services.events import publish_event
from app.services.pool import ConnectionPoolManager
from app.services.sync_live_log import LIVE_LOG_STORE
from app.services.sql_dialect import placeholder, quote_ident
from app.services.sync_convert import map_type_for_create
from app.db.adapters.base import ColumnInfo
from app.db.adapters.dbf_adapter import _coerce_value_for_dbf

logger = logging.getLogger(__name__)

VALID_BRIDGE_STATUSES = ("running", "ok", "error", "stopped")
BRIDGE_KINDS = ("dbf", "sqlite")  # файловые виды, допустимые на стороне файла
BRIDGE_DB_TARGETS = ("mysql",)  # виды БД-приемника (sqlite - только тесты движка)

# Пакет строк между записями в живой лог/журнал
BRIDGE_BATCH_SIZE = 500

# DBF-поля длиннее 254 символов не бывают: длинные тексты обрезаются
DBF_TEXT_LIMIT = 254


# ---------- Журнал прогонов (bridge_runs) ----------

def try_start_bridge_run(
    *,
    direction: str,
    mode: str,
    file_connection_id: int | None,
    db_connection_id: int,
    file_table: str,
    db_table: str,
    file_path: str | None,
    user: str,
) -> int:
    """Регистрирует прогон моста и возвращает его id."""
    with service_db_session() as conn:
        cur = conn.execute(
            "INSERT INTO bridge_runs "
            "(direction, mode, file_connection_id, db_connection_id, file_table, db_table, "
            "file_path, user, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running')",
            (
                direction,
                mode,
                file_connection_id,
                db_connection_id,
                file_table,
                db_table,
                file_path,
                user,
            ),
        )
        return int(cur.lastrowid)


def finish_bridge_run(
    run_id: int,
    *,
    status: str,
    message: str | None = None,
    stats: dict[str, Any] | None = None,
    output_path: str | None = None,
) -> None:
    """Завершает прогон моста: статус, сообщение, статистика, путь файла."""
    if status not in VALID_BRIDGE_STATUSES:
        status = "error"
    stats_text = json.dumps(stats, ensure_ascii=False) if stats else None
    with service_db_session() as conn:
        conn.execute(
            "UPDATE bridge_runs SET finished_at = datetime('now'), status = ?, "
            "message = ?, stats = ?, output_path = ? WHERE id = ?",
            (status, message, stats_text, output_path, run_id),
        )


def list_bridge_runs(
    *,
    direction: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Журнал прогонов моста, новые первыми; опциональный фильтр направления."""
    where_sql = ""
    params: list[Any] = []
    if direction:
        where_sql = " WHERE direction = ?"
        params.append(direction)
    safe_limit = max(1, min(int(limit), 500))
    with service_db_session() as conn:
        rows = conn.execute(
            f"SELECT * FROM bridge_runs{where_sql} ORDER BY id DESC LIMIT {int(safe_limit)}",
            params,
        ).fetchall()
    return [_bridge_run_row_to_dict(row) for row in rows]


def get_bridge_run(run_id: int) -> dict[str, Any]:
    """Один прогон журнала; 404, если не найден."""
    with service_db_session() as conn:
        row = conn.execute("SELECT * FROM bridge_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise AppError(
            code="bridge_run_not_found",
            message=f"Прогон моста id={run_id} не найден в журнале",
            http_status=404,
        )
    return _bridge_run_row_to_dict(row)


def clear_bridge_runs(*, running_only: bool = False) -> dict[str, Any]:
    """Очищает журнал прогонов моста.

    Выполняющиеся прогоны (status='running') сохраняются: их поток еще пишет
    статистику и финальный статус в ту же строку журнала.
    """
    with service_db_session() as conn:
        cur = conn.execute("DELETE FROM bridge_runs WHERE status != 'running'")
        removed_finished = int(cur.rowcount)
        running_before = int(
            conn.execute("SELECT COUNT(*) FROM bridge_runs WHERE status = 'running'").fetchone()[0]
        )
    return {
        "runs": removed_finished,
        "kept_running": running_before,
        "cleared_all": not running_only,
    }


def delete_bridge_run(run_id: int) -> bool:
    """Удаляет один прогон из журнала (выполняющийся нельзя)."""
    with service_db_session() as conn:
        row = conn.execute("SELECT status FROM bridge_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return False
        if row["status"] == "running":
            raise AppError(
                code="bridge_run_is_running",
                message=f"Прогон id={run_id} выполняется и не может быть удален",
                http_status=409,
            )
        conn.execute("DELETE FROM bridge_runs WHERE id = ?", (run_id,))
        return True


def _bridge_run_row_to_dict(row: Any) -> dict[str, Any]:
    data = dict(row)
    stats_raw = data.pop("stats", None)
    stats: dict[str, Any] = {}
    if stats_raw:
        try:
            stats = json.loads(stats_raw)
        except (TypeError, ValueError):
            stats = {}
    data["stats"] = stats
    return data


# ---------- Живой лог моста ----------

def bridge_log(
    run_id: int,
    message: str,
    *,
    level: str = "info",
    phase: str | None = None,
    status: str | None = None,
    stats: dict[str, Any] | None = None,
) -> None:
    """Строка живого лога моста: в буфер (REST-история) и в ws_events."""
    entry = LIVE_LOG_STORE.append(
        run_id=run_id,
        task_id=run_id,  # под-вкладка моста = прогон; id задач не участвуют
        task_name=f"Мост файл↔БД #{run_id}",
        dry_run=False,
        level=level,
        message=message,
        phase=phase,
        status=status,
        stats=stats,
    )
    publish_event(
        {
            "type": "bridge_log",
            "bridge_run_id": run_id,
            "entry": entry,
            "phase": phase,
            "status": status,
        }
    )


# ---------- Общие проверки ----------

def _get_stored(connection_id: int):
    stored = get_connection(connection_id)
    return stored


def _resolve_file_side(
    file_connection_id: int,
    file_table: str,
) -> tuple[Any, Any]:
    """Проверяет файловое подключение (dbf или sqlite-staging) и таблицу.

    Возвращает (stored, config) для файловой стороны.
    """
    stored = _get_stored(file_connection_id)
    if stored.kind not in BRIDGE_KINDS:
        raise AppError(
            code="invalid_file_source_kind",
            message=(
                f"Файловое подключение id={file_connection_id} имеет тип "
                f"'{stored.kind}', ожидается dbf (.dbf/.mdt) или sqlite (staging)"
            ),
            http_status=400,
        )
    if stored.kind == "sqlite" and not (stored.params or {}).get("staging"):
        raise AppError(
            code="invalid_file_source_kind",
            message=(
                f"Sqlite-подключение id={file_connection_id} не является staging "
                "файла (мост работает с файловыми источниками)"
            ),
            http_status=400,
        )
    config = get_connection_config(file_connection_id)
    return stored, config


def _resolve_db_side(db_connection_id: int):
    """Проверяет подключение-приемник MySQL и возвращает (stored, config).

    Sqlite допускается только в тестах движка (BRIDGE_DB_TARGETS): у
    адаптеров одинаковый интерфейс select/execute/begin/commit, поэтому
    прогон не зависит от СУБД.
    """
    stored = _get_stored(db_connection_id)
    if stored.kind not in BRIDGE_DB_TARGETS:
        raise AppError(
            code="invalid_db_target_kind",
            message=(
                f"Приемник id={db_connection_id} имеет тип '{stored.kind}', "
                "мост записывает данные в MySQL"
            ),
            http_status=400,
        )
    config = get_connection_config(db_connection_id)
    return stored, config


def _safe_ident(name: str) -> str:
    """Имя таблицы/файла без опасных символов (для имени файла на диске)."""
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "")).strip("._")
    return clean or "bridge"


# ---------- Запись файла в БД ----------

def run_file_to_db(
    *,
    run_id: int,
    pool_manager: ConnectionPoolManager,
    file_connection_id: int,
    file_table: str,
    db_connection_id: int,
    db_table: str,
    mode: str = "replace",
    create_table: bool = True,
    user: str,
    stop_event: Any = None,
) -> dict[str, Any]:
    """Переносит таблицу файлового источника в таблицу MySQL.

    Повторяет паттерн MdtWrite/WriteRunsFiles из Main: чтение строк источника
    пакетами, INSERT в приемник, при сбое - откат и статус error, успех -
    строка в журнал и финальная статистика.
    """
    stats = {
        "processed": 0,
        "inserted": 0,
        "failed": 0,
        "columns": 0,
        "table_created": False,
        "duration_ms": 0,
    }
    started = monotonic()

    try:
        # Проверки сторон внутри try: прогон уже зарегистрирован в журнале,
        # любая ошибка должна завершить его статусом error (паттерн MdtWrite)
        stored_file, file_config = _resolve_file_side(file_connection_id, file_table)
        stored_db, db_config = _resolve_db_side(db_connection_id)

        bridge_log(
            run_id,
            f"Прогон #{run_id} «файл → БД» запущен: "
            f"{stored_file.name}.{file_table} → {stored_db.name}.{db_table} "
            f"(режим {mode}, пользователь {user})",
            phase="start",
            status="running",
        )

        with pool_manager.checkout(file_connection_id, file_config) as file_adapter:
            # Колонки источника (порядок важен для INSERT)
            columns: list[ColumnInfo] = file_adapter.list_columns(file_table)
            if not columns:
                raise AppError(
                    code="table_not_found",
                    message=f"Таблица '{file_table}' не найдена в '{stored_file.name}'",
                    http_status=404,
                )
            stats["columns"] = len(columns)
            # SQL строится в синтаксисе фактического приемника (у MySQL
            # плейсхолдер %s, у sqlite и dbf - ?)
            dst_kind = stored_db.kind
            qualified = quote_ident(dst_kind, db_table)
            insert_sql = (
                f"INSERT INTO {qualified} ("
                + ", ".join(quote_ident(dst_kind, c.name) for c in columns)
                + ") VALUES ("
                + ", ".join(placeholder(dst_kind) for _ in columns)
                + ")"
            )

            with pool_manager.checkout(db_connection_id, db_config) as db_adapter:
                if stored_db.read_only:
                    raise AppError(
                        code="read_only_target",
                        message="Подключение MySQL открыто в режиме только для чтения",
                        http_status=400,
                    )
                existing = {t.name.casefold(): t for t in db_adapter.list_tables()}
                if db_table.casefold() not in existing:
                    if not create_table:
                        raise AppError(
                            code="table_not_found",
                            message=(
                                f"Таблица '{db_table}' отсутствует в приемнике и "
                                "автосоздание выключено"
                            ),
                            http_status=404,
                        )
                    _create_db_table(db_adapter, stored_db.kind, db_table, columns)
                    stats["table_created"] = True
                    bridge_log(
                        run_id,
                        f"Создана таблица приемника {db_table} ({len(columns)} колонок)",
                        phase="schema",
                        level="warning",
                    )
                else:
                    bridge_log(
                        run_id,
                        f"Таблица приемника {db_table} уже существует ({mode})",
                        phase="schema",
                    )

                total_rows = _count_source_rows(file_adapter, file_table)
                bridge_log(
                    run_id,
                    f"Строк в источнике: {total_rows}; колонок: {len(columns)}",
                    phase="prepare",
                )

                db_adapter.begin()
                try:
                    if mode == "replace":
                        del_result = db_adapter.execute(f"DELETE FROM {qualified}")
                        bridge_log(
                            run_id,
                            f"Режим замены: удалено {max(del_result.row_count, 0)} "
                            "строк приемника",
                            phase="writing",
                        )
                    offset = 0
                    while True:
                        if stop_event is not None and stop_event.is_set():
                            raise AppError(
                                code="bridge_cancelled",
                                message="Прогон моста остановлен пользователем",
                                http_status=409,
                            )
                        page = _read_source_page(
                            file_adapter, file_table, columns, BRIDGE_BATCH_SIZE, offset
                        )
                        if not page:
                            break
                        for row in page:
                            stats["processed"] += 1
                            try:
                                db_adapter.execute(insert_sql, _row_params(row))
                                stats["inserted"] += 1
                            except Exception as row_exc:
                                stats["failed"] += 1
                                bridge_log(
                                    run_id,
                                    f"Строка {stats['processed']}: ошибка записи: {row_exc}",
                                    level="error",
                                    phase="writing",
                                )
                        bridge_log(
                            run_id,
                            f"Записано {stats['inserted']} из {total_rows} строк "
                            f"(пакет {BRIDGE_BATCH_SIZE})",
                            phase="writing",
                            stats=dict(stats, duration_ms=int((monotonic() - started) * 1000)),
                        )
                        offset += BRIDGE_BATCH_SIZE
                    db_adapter.commit()
                except Exception:
                    try:
                        db_adapter.rollback()
                    except Exception:
                        logger.exception("Не удалось откатить транзакцию моста")
                    raise

    except AppError as exc:
        if exc.code == "bridge_cancelled":
            _finish_error(run_id, stats, started, str(exc), "stopped")
            raise
        _finish_error(run_id, stats, started, str(exc), "error")
        raise
    except Exception as exc:
        _finish_error(run_id, stats, started, str(exc), "error")
        raise

    stats["duration_ms"] = int((monotonic() - started) * 1000)
    run_status = "error" if stats["failed"] else "ok"
    message = (
        f"Файл записан в БД: вставлено {stats['inserted']}, ошибок {stats['failed']} "
        f"за {stats['duration_ms']} мс"
    )
    bridge_log(
        run_id,
        f"Прогон #{run_id} завершен: {message}",
        level="info" if run_status == "ok" else "error",
        phase="finish",
        status=run_status,
        stats=dict(stats),
    )
    finish_bridge_run(run_id, status=run_status, message=message, stats=dict(stats))
    log_operation(
        user=user,
        connection_id=db_connection_id,
        action="bridge_file_to_db",
        object_name=f"{stored_file.name}.{file_table} -> {stored_db.name}.{db_table}",
        details={"mode": mode, **dict(stats)},
        rows_affected=stats["inserted"],
        duration_ms=stats["duration_ms"],
        status="ok" if run_status == "ok" else "error",
    )
    return {"run_id": run_id, "status": run_status, "stats": dict(stats), "message": message}


def _finish_error(
    run_id: int,
    stats: dict[str, Any],
    started: float,
    message: str,
    status: str,
) -> None:
    """Записывает неудачный итог прогона в журнал и живой лог."""
    stats = dict(stats)
    stats["duration_ms"] = int((monotonic() - started) * 1000)
    bridge_log(
        run_id,
        f"Прогон #{run_id} прерван: {message}",
        level="error",
        phase="finish",
        status=status,
        stats=stats,
    )
    finish_bridge_run(run_id, status=status, message=message, stats=stats)


def _create_db_table(
    db_adapter: Any,
    dst_kind: str,
    table: str,
    columns: list[ColumnInfo],
) -> None:
    """Создает таблицу приемника по колонкам источника (паттерн MdtWrite)."""
    defs = [
        f"{quote_ident(dst_kind, c.name)} {map_type_for_create(c, dst_kind)}"
        + (" NULL" if c.nullable else " NOT NULL")
        for c in columns
    ]
    qualified = quote_ident(dst_kind, table)
    db_adapter.execute(f"CREATE TABLE {qualified} ({', '.join(defs)})")


def _count_source_rows(adapter: Any, table: str) -> int:
    result = adapter.select(f"SELECT COUNT(*) FROM {quote_ident('sqlite', table)}")
    return int(result.rows[0][0]) if result.rows else 0


def _read_source_page(
    adapter: Any,
    table: str,
    columns: list[ColumnInfo],
    limit: int,
    offset: int,
) -> list[list[Any]]:
    """Страница строк источника в порядке колонок columns."""
    cols_sql = ", ".join(quote_ident("sqlite", c.name) for c in columns)
    sql = f"SELECT {cols_sql} FROM {quote_ident('sqlite', table)} LIMIT ? OFFSET ?"
    result = adapter.select(sql, [limit, offset])
    return [list(row) for row in result.rows]


def _row_params(row: list[Any]) -> list[Any]:
    """Приводит значения строки к параметрам PyMySQL (Decimal -> float и т.п.)."""
    from decimal import Decimal

    params: list[Any] = []
    for value in row:
        if isinstance(value, Decimal):
            params.append(float(value))
        elif isinstance(value, memoryview):
            params.append(bytes(value))
        else:
            params.append(value)
    return params


# ---------- Преобразование таблицы БД в файл ----------

def run_db_to_file(
    *,
    run_id: int,
    pool_manager: ConnectionPoolManager,
    db_connection_id: int,
    db_table: str,
    file_table: str | None = None,
    mode: str = "replace",
    user: str,
    stop_event: Any = None,
) -> dict[str, Any]:
    """Выгружает таблицу MySQL в новый .dbf файл на сервере.

    Аналог CSVWrite/DBFWrite из Main (данные из таблицы БД -> файл):
    строки читаются пакетами, пишутся в dbf.Table через append, файл
    сохраняется в каталог bridge_dir и регистрируется как dbf-подключение,
    чтобы результат сразу был открыт в приложении.
    """
    target_name = (file_table or f"{db_table}").strip() or db_table
    safe_name = _safe_ident(target_name)

    stats = {
        "processed": 0,
        "written": 0,
        "failed": 0,
        "columns": 0,
        "duration_ms": 0,
    }
    started = monotonic()

    bridge_dir = get_settings().bridge_dir
    bridge_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dbf_path = bridge_dir / f"{safe_name}_{stamp}.dbf"

    created_conn_id: int | None = None
    try:
        # Проверка подключения-приемника внутри try: ошибка завершает прогон
        stored_db, db_config = _resolve_db_side(db_connection_id)
        bridge_log(
            run_id,
            f"Прогон #{run_id} «БД → файл» запущен: {stored_db.name}.{db_table} "
            f"→ файл {safe_name}.dbf (пользователь {user})",
            phase="start",
            status="running",
        )
        with pool_manager.checkout(db_connection_id, db_config) as db_adapter:
            columns: list[ColumnInfo] = db_adapter.list_columns(db_table)
            if not columns:
                raise AppError(
                    code="table_not_found",
                    message=f"Таблица '{db_table}' не найдена в БД '{stored_db.name}'",
                    http_status=404,
                )
            stats["columns"] = len(columns)
            fields = _dbf_field_defs(columns)
            bridge_log(
                run_id,
                f"Колонок: {len(columns)}; поля DBF: {'; '.join(fields)}",
                phase="prepare",
            )

            tbl = dbf.Table(str(dbf_path), "; ".join(fields), codepage="cp1251")
            tbl.open(mode=dbf.READ_WRITE)
            try:
                total_rows = int(
                    db_adapter.select(
                        f"SELECT COUNT(*) FROM {quote_ident('mysql', db_table)}"
                    ).rows[0][0]
                )
                bridge_log(
                    run_id,
                    f"Строк в таблице MySQL: {total_rows}",
                    phase="prepare",
                )
                cols_sql = ", ".join(quote_ident("mysql", c.name) for c in columns)
                qualified = quote_ident("mysql", db_table)
                order_sql = ", ".join(quote_ident("mysql", c.name) for c in columns[:1])
                offset = 0
                while True:
                    if stop_event is not None and stop_event.is_set():
                        raise AppError(
                            code="bridge_cancelled",
                            message="Прогон моста остановлен пользователем",
                            http_status=409,
                        )
                    sql = (
                        f"SELECT {cols_sql} FROM {qualified} "
                        f"ORDER BY {order_sql} LIMIT %s OFFSET %s"
                    )
                    result = db_adapter.select(sql, [BRIDGE_BATCH_SIZE, offset])
                    rows = [list(row) for row in result.rows]
                    if not rows:
                        break
                    for row in rows:
                        stats["processed"] += 1
                        record = {}
                        for column, value in zip(columns, row):
                            record[column.name] = _mysql_to_dbf_value(value, column)
                        try:
                            tbl.append(record)
                            stats["written"] += 1
                        except Exception as row_exc:
                            stats["failed"] += 1
                            bridge_log(
                                run_id,
                                f"Строка {stats['processed']}: ошибка записи в DBF: {row_exc}",
                                level="error",
                                phase="writing",
                            )
                    bridge_log(
                        run_id,
                        f"Выгружено {stats['written']} из {total_rows} строк "
                        f"(пакет {BRIDGE_BATCH_SIZE})",
                        phase="writing",
                        stats=dict(stats, duration_ms=int((monotonic() - started) * 1000)),
                    )
                    offset += BRIDGE_BATCH_SIZE
            finally:
                tbl.close()

        # Файл готов: регистрируем dbf-подключение, чтобы он был «открыт»
        conn_label = f"{safe_name} [из БД]"
        stored_conn = create_connection(
            name=conn_label,
            kind="dbf",
            params={
                "folder_path": str(dbf_path),
                "encoding": "cp1251",
                "original_filename": dbf_path.name,
                "bridge_run_id": run_id,
            },
            read_only=True,
        )
        created_conn_id = stored_conn.id
        bridge_log(
            run_id,
            f"Файл зарегистрирован как подключение «{stored_conn.name}» (id={stored_conn.id})",
            phase="finish",
        )

    except AppError as exc:
        _dbf_path_cleanup(dbf_path)
        if exc.code == "bridge_cancelled":
            _finish_error(run_id, stats, started, str(exc), "stopped")
            raise
        _finish_error(run_id, stats, started, str(exc), "error")
        raise
    except Exception as exc:
        _dbf_path_cleanup(dbf_path)
        _finish_error(run_id, stats, started, str(exc), "error")
        raise

    stats["duration_ms"] = int((monotonic() - started) * 1000)
    run_status = "error" if stats["failed"] else "ok"
    message = (
        f"Таблица выгружена в файл: записано {stats['written']}, ошибок {stats['failed']} "
        f"за {stats['duration_ms']} мс"
    )
    bridge_log(
        run_id,
        f"Прогон #{run_id} завершен: {message}",
        level="info" if run_status == "ok" else "error",
        phase="finish",
        status=run_status,
        stats=dict(stats),
    )
    finish_bridge_run(
        run_id,
        status=run_status,
        message=message,
        stats=dict(stats),
        output_path=str(dbf_path),
    )
    log_operation(
        user=user,
        connection_id=db_connection_id,
        action="bridge_db_to_file",
        object_name=f"{stored_db.name}.{db_table} -> {dbf_path.name}",
        details={"mode": mode, "file_path": str(dbf_path), **dict(stats)},
        rows_affected=stats["written"],
        duration_ms=stats["duration_ms"],
        status="ok" if run_status == "ok" else "error",
    )
    return {
        "run_id": run_id,
        "status": run_status,
        "stats": dict(stats),
        "message": message,
        "file_path": str(dbf_path),
        "file_name": dbf_path.name,
        "connection_id": created_conn_id,
        "connection_name": conn_label,
    }


def _dbf_path_cleanup(dbf_path: Path) -> None:
    """Удаляет недописанный файл при сбое (и его sidecar-файлы библиотеки)."""
    for suffix in ("", ".dbt", ".cgp"):
        try:
            Path(str(dbf_path) + suffix).unlink(missing_ok=True)
        except OSError:
            pass


def _dbf_field_defs(columns: list[ColumnInfo]) -> list[str]:
    """Описания полей DBF по колонкам MySQL (имя C(n)/N(n,s)/D/L)."""
    from app.services.values import family_of

    defs: list[str] = []
    for column in columns:
        name = _safe_ident(column.name)[:10] or "F"
        length = column.max_length or 0
        family = family_of(column.data_type)
        if family == "integer":
            defs.append(f"{name} N(18,0)")
        elif family in ("float", "decimal"):
            defs.append(f"{name} N(18,4)")
        elif family == "bool":
            defs.append(f"{name} L")
        elif family == "date":
            defs.append(f"{name} D")
        elif family == "datetime":
            # DBF не имеет datetime: пишем дату, время теряется
            defs.append(f"{name} D")
        elif family == "binary":
            # BLOB в DBF не помещается: шестнадцатеричный текст
            defs.append(f"{name} C({DBF_TEXT_LIMIT})")
        else:
            size = max(1, min(length or 50, DBF_TEXT_LIMIT))
            defs.append(f"{name} C({size})")
    if not defs:
        defs.append("F1 C(10)")
    return defs


def _mysql_to_dbf_value(value: Any, column: ColumnInfo) -> Any:
    """Значение MySQL к типу поля DBF (для tbl.append)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()[:DBF_TEXT_LIMIT]
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        # dbf-библиотека строго принимает Decimal для N
        from decimal import Decimal

        return Decimal(str(round(value, 4)))
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return value[:DBF_TEXT_LIMIT]
    return str(value)[:DBF_TEXT_LIMIT]
