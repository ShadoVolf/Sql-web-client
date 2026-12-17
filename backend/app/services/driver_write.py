"""Запись файлов результатов специализированных установок в БД по логике
драйверов Main/src/java/servlets/SyncFiles (Этап 19).

Драйверы и их таблицы (как в Main, имена по умолчанию, оператор может
переопределить любое имя; несуществующие таблицы создаются):

- KH7700 (файл .dbf, драйвер DBFWrite/CopyDBF):
    данные -> таблица KH7700 (или TTS100 у MDTWrite_1), построчные INSERT;
    метаданные файла (FileName, FileSize, File_ID, File_MD5, M_Type,
    Machine) добавляются к каждой строке (addFilesData);
    итог: строка в saunders (dbWrite), флаг WriteBD=1 в files;
    копия данных - в MS_Files (zip-архив строк, как WriteToMSFiles).
- TTS100 (файл .mdt, драйвер MDTWrite_1): то же, что KH7700, но таблица
    данных TTS100; .mdt читается как DBF (MDT - аналог dBase IV).
- W2200 (файл .mdb, драйвер WriteRunsW2200): каждая таблица Access
    (7 таблиц NPK2ServerConstants.W2200Tables) -> Runs_<имя> с колонкой
    Runs_ID; метаданные файла -> Run_files (WriteRunsFiles.UpdateTable).
- Saunders (файл .mdb, драйвер MdbWrite.copyDBSaunders): таблицы Access
    Crystal Data / Configuration / Post Process Data / Setup Data /
    Setup File Headers / Temperature Table -> 6 таблиц MySQL с
    нормализацией колонок (как writeCrystalData и др.) + saunders/files.

Прогон выполняется в фоне, пишет живой лог (LIVE_LOG_STORE + ws_events
``bridge_log``) и журнал в driver_runs (с очисткой, выполняющиеся
прогоны сохраняются) - как у моста Этапа 18.

Значения колонок Machine и M_Type выбираются оператором из справочника
machines базы-приемника (по Name): Machine = machines.IP,
M_Type = machines.M_Type.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import zipfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import Any

import dbf

from app.core.errors import AppError
from app.db.service_db import service_db_session
from app.services.audit import log_operation
from app.services.connections import get_connection, get_connection_config
from app.services.events import publish_event
from app.services.pool import ConnectionPoolManager
from app.services.sql_dialect import placeholder, quote_ident
from app.services.sync_live_log import LIVE_LOG_STORE

logger = logging.getLogger(__name__)

VALID_DRIVER_STATUSES = ("running", "ok", "error", "stopped")

# ----------------------------------------------------------------Драйверы

# Таблицы W2200 (NPK2ServerConstants.W2200Tables)
W2200_SOURCE_TABLES = (
    "Configuration",
    "Crystal Measurements",
    "General Storage",
    "Run Information",
    "Setup File Headers",
    "Setup Measurements",
    "Temperature Table",
)

# Таблицы Saunders (MdbWrite: crystal data, configuration, ...)
SAUNDERS_SOURCE_TABLES = (
    "Crystal Data",
    "Configuration",
    "Post Process Data",
    "Setup Data",
    "Setup File Headers",
    "Temperature Table",
)

# Копия данных файла в zip (WriteToMSFiles)
MS_FILES_ZIP_PREFIX = "filedata"

# Справочник установок оператора: Name -> (IP -> Machine, M_Type)
DEFAULT_MACHINES_TABLE = "machines"


def _drivers_catalog() -> dict[str, dict[str, Any]]:
    """Каталог драйверов: формат файла, таблицы по умолчанию, описание.

    Таблицы по умолчанию - как в Main; оператор может переопределить любое
    имя на вкладке (в том числе для тестовых баз).
    """
    return {
        "kh7700": {
            "label": "KH7700 (.dbf, Kolinker)",
            "file_kinds": ("dbf",),
            "file_extensions": (".dbf",),
            "tables": {
                "data": "KH7700",  # CopyDBF("KH7700")
                "files": "files",  # FilesUpdate: WriteBD=1
                "saunders": "saunders",  # dbWrite
                "ms_files": "MS_Files",  # WriteToMSFiles
                "machines": DEFAULT_MACHINES_TABLE,  # справочник установок (Machine/M_Type)
            },
            "writes": ("data", "files", "saunders", "ms_files"),
            # драйвер пишет колонки Machine/M_Type - установка выбирается оператором
            "machine_columns": True,
            "description": (
                "DBFWrite/CopyDBF: построчная запись .dbf в таблицу данных; "
                "метаданные файла в saunders; флаг WriteBD в files; копия в MS_Files"
            ),
        },
        "tts100": {
            "label": "TTS100 (.mdt, Run-файл)",
            "file_kinds": ("dbf",),
            "file_extensions": (".mdt",),
            "tables": {
                "data": "TTS100",  # MDTWrite_1: CopyDBF("TTS100")
                "files": "files",
                "saunders": "saunders",
                "ms_files": "MS_Files",
                "machines": DEFAULT_MACHINES_TABLE,
            },
            "writes": ("data", "files", "saunders", "ms_files"),
            "machine_columns": True,
            "description": (
                "MDTWrite_1: .mdt читается как DBF (dBase IV), запись в таблицу "
                "TTS100; метаданные в saunders; флаг WriteBD в files; копия в MS_Files"
            ),
        },
        "w2200": {
            "label": "W2200 (.mdb, Run-файл)",
            "file_kinds": ("mdb",),
            "file_extensions": (".mdb", ".accdb", ".qcc", ".run"),
            "tables": {
                # Runs_<таблица> для каждой из 7 таблиц (NPK2ServerConstants.W2200Tables)
                **{
                    f"runs_{name.lower().replace(' ', '_')}": f"Runs_{name}"
                    for name in W2200_SOURCE_TABLES
                },
                "run_files": "Run_files",  # WriteRunsFiles.UpdateTable
                "files": "files",
            },
            "writes": tuple(
                [f"runs_{name.lower().replace(' ', '_')}" for name in W2200_SOURCE_TABLES]
                + ["run_files", "files"]
            ),
            "description": (
                "WriteRunsW2200: 7 таблиц Access -> Runs_<имя> с колонкой Runs_ID; "
                "MD5/Size/Date файла -> Run_files"
            ),
        },
        "saunders": {
            "label": "Saunders (.mdb)",
            "file_kinds": ("mdb",),
            "file_extensions": (".mdb", ".accdb", ".qcc", ".run"),
            "tables": {
                # 6 таблиц MySQL как в MdbWrite (имена с пробелами)
                "crystal_data": "crystal data",
                "configuration": "configuration",
                "post_process_data": "post process data",
                "setup_data": "setup data",
                "setup_file_headers": "setup file headers",
                "temperature_table": "temperature table",
                "files": "files",
                "saunders": "saunders",
                "machines": DEFAULT_MACHINES_TABLE,
            },
            "writes": (
                "crystal_data",
                "configuration",
                "post_process_data",
                "setup_data",
                "setup_file_headers",
                "temperature_table",
                "files",
                "saunders",
            ),
            "machine_columns": True,
            "description": (
                "MdbWrite.copyDBSaunders: 6 таблиц Access с нормализацией колонок "
                "(crystal data, configuration, ...); итог: строка в saunders, "
                "флаг WriteBD в files"
            ),
        },
    }


DRIVERS = _drivers_catalog()


# ----------------------------------------------------------------Журнал


def try_start_driver_run(
    *,
    driver: str,
    file_connection_id: int,
    db_connection_id: int,
    file_table: str,
    user: str,
) -> int:
    """Регистрирует прогон драйверной записи и возвращает его id."""
    with service_db_session() as conn:
        cur = conn.execute(
            "INSERT INTO driver_runs "
            "(driver, file_connection_id, db_connection_id, file_table, user, status) "
            "VALUES (?, ?, ?, ?, ?, 'running')",
            (driver, file_connection_id, db_connection_id, file_table, user),
        )
        return int(cur.lastrowid)


def finish_driver_run(
    run_id: int,
    *,
    status: str,
    message: str | None = None,
    stats: dict[str, Any] | None = None,
) -> None:
    """Завершает прогон: статус, сообщение, статистика."""
    if status not in VALID_DRIVER_STATUSES:
        status = "error"
    stats_text = json.dumps(stats, ensure_ascii=False) if stats else None
    with service_db_session() as conn:
        conn.execute(
            "UPDATE driver_runs SET finished_at = datetime('now'), status = ?, "
            "message = ?, stats = ? WHERE id = ?",
            (status, message, stats_text, run_id),
        )


def list_driver_runs(limit: int = 100) -> list[dict[str, Any]]:
    """Журнал прогонов драйверной записи, новые первыми."""
    safe_limit = max(1, min(int(limit), 500))
    with service_db_session() as conn:
        rows = conn.execute(
            f"SELECT * FROM driver_runs ORDER BY id DESC LIMIT {int(safe_limit)}"
        ).fetchall()
    result = []
    for row in rows:
        data = dict(row)
        stats_raw = data.pop("stats", None)
        stats: dict[str, Any] = {}
        if stats_raw:
            try:
                stats = json.loads(stats_raw)
            except (TypeError, ValueError):
                stats = {}
        data["stats"] = stats
        result.append(data)
    return result


def get_driver_run(run_id: int) -> dict[str, Any]:
    """Один прогон журнала; 404, если не найден."""
    with service_db_session() as conn:
        row = conn.execute("SELECT * FROM driver_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise AppError(
            code="driver_run_not_found",
            message=f"Прогон драйверной записи id={run_id} не найден в журнале",
            http_status=404,
        )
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


def clear_driver_runs() -> dict[str, Any]:
    """Очищает журнал драйверных прогонов (выполняющиеся сохраняются)."""
    with service_db_session() as conn:
        cur = conn.execute("DELETE FROM driver_runs WHERE status != 'running'")
        removed = int(cur.rowcount)
        running = int(
            conn.execute("SELECT COUNT(*) FROM driver_runs WHERE status = 'running'").fetchone()[0]
        )
    return {"runs": removed, "kept_running": running}


def delete_driver_run(run_id: int) -> bool:
    """Удаляет один завершенный прогон из журнала."""
    with service_db_session() as conn:
        row = conn.execute("SELECT status FROM driver_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return False
        if row["status"] == "running":
            raise AppError(
                code="driver_run_is_running",
                message=f"Прогон id={run_id} выполняется и не может быть удален",
                http_status=409,
            )
        conn.execute("DELETE FROM driver_runs WHERE id = ?", (run_id,))
        return True


# ----------------------------------------------------------------Живой лог


def driver_log(
    run_id: int,
    message: str,
    *,
    level: str = "info",
    phase: str | None = None,
    status: str | None = None,
    stats: dict[str, Any] | None = None,
) -> None:
    """Строка живого лога драйверной записи: буфер + ws_events."""
    entry = LIVE_LOG_STORE.append(
        run_id=run_id,
        task_id=run_id,
        task_name=f"Драйверная запись #{run_id}",
        dry_run=False,
        level=level,
        message=message,
        phase=phase,
        status=status,
        stats=stats,
    )
    publish_event(
        {
            "type": "bridge_log",  # фронтенд вкладки Этапа 18 слушает эти события
            "bridge_run_id": run_id,
            "driver_run_id": run_id,
            "entry": entry,
            "phase": phase,
            "status": status,
        }
    )


# ----------------------------------------------------------------Хелперы


def _md5_of_file(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_table(name: str) -> str:
    """Имя таблицы по умолчанию, как в Main, приведенное к безопасному идентификатору."""
    clean = str(name or "").strip()
    if not clean:
        raise AppError(
            code="invalid_table_name",
            message="Имя таблицы не может быть пустым",
            http_status=400,
        )
    return clean


def _resolve_tables(driver: str, overrides: dict[str, str] | None) -> dict[str, str]:
    """Итоговые имена таблиц драйвера: умолчания, переопределенные оператором."""
    spec = DRIVERS[driver]
    tables = dict(spec["tables"])
    if overrides:
        for key, value in overrides.items():
            if key in tables and str(value or "").strip():
                tables[key] = _safe_table(value)
    return tables


def _resolve_file_connection(connection_id: int, driver: str):
    """Файловое подключение + проверка вида под драйвер."""
    stored = get_connection(connection_id)
    spec = DRIVERS[driver]
    if stored.kind not in spec["file_kinds"]:
        raise AppError(
            code="invalid_file_source_kind",
            message=(
                f"Драйвер '{driver}' ожидает файловое подключение вида "
                f"{' или '.join(spec['file_kinds'])}, получен '{stored.kind}'"
            ),
            http_status=400,
        )
    config = get_connection_config(connection_id)
    return stored, config


def _resolve_db_connection(connection_id: int):
    """Подключение-приемник (MySQL или sqlite для тестов движка)."""
    stored = get_connection(connection_id)
    if stored.kind not in ("mysql", "sqlite"):
        raise AppError(
            code="invalid_db_target_kind",
            message=(
                f"Приемник id={connection_id} имеет тип '{stored.kind}', "
                "драйверная запись выполняется в MySQL (или sqlite для тестов)"
            ),
            http_status=400,
        )
    config = get_connection_config(connection_id)
    return stored, config


# -------------------------------------------------------Справочник установок


def _machines_columns(db_adapter: Any, table: str) -> dict[str, str]:
    """Словарь fold(имя) -> каноническое имя колонок таблицы machines."""
    return {c.name.casefold(): c.name for c in db_adapter.list_columns(table)}


def _require_machines_column(columns: dict[str, str], wanted: str, table: str) -> str:
    canonical = columns.get(wanted.casefold())
    if not canonical:
        raise AppError(
            code="machines_column_missing",
            message=f"В таблице установок '{table}' нет колонки '{wanted}'",
            http_status=400,
        )
    return canonical


def _ensure_machines_table(db_adapter: Any, table: str) -> None:
    """Таблица установок должна существовать: Machine/M_Type берутся из нее."""
    existing = {t.name.casefold() for t in db_adapter.list_tables()}
    if table.casefold() not in existing:
        raise AppError(
            code="machines_table_missing",
            message=(
                f"Таблица установок '{table}' не найдена в базе-приемнике: "
                "значения Machine (IP) и M_Type выбираются из справочника machines"
            ),
            http_status=404,
        )


def _load_write_machines(
    db_adapter: Any,
    dst_kind: str,
    table: str,
) -> list[dict[str, Any]]:
    """Установки справочника: Name, IP, M_Type, Type, Function (для оператора).

    Оператор выбирает установку по Name; Machine = machines.IP,
    M_Type = machines.M_Type (как в приеме файлов Main).
    """
    _ensure_machines_table(db_adapter, table)
    columns = _machines_columns(db_adapter, table)
    name_col = _require_machines_column(columns, "Name", table)
    ip_col = columns.get("ip")
    m_type_col = columns.get("m_type")
    type_col = columns.get("type")
    function_col = columns.get("function")
    select_cols = [col for col in (name_col, ip_col, m_type_col, type_col, function_col) if col]
    result = db_adapter.select(
        "SELECT "
        + ", ".join(quote_ident(dst_kind, col) for col in select_cols)
        + " FROM "
        + quote_ident(dst_kind, table)
    )
    machines: list[dict[str, Any]] = []
    for values in result.rows:
        by_column = {col: _param_value(v) for col, v in zip(select_cols, values, strict=False)}
        machines.append(
            {
                "name": by_column.get(name_col),
                "ip": by_column.get(ip_col) if ip_col else None,
                "m_type": by_column.get(m_type_col) if m_type_col else None,
                "type": by_column.get(type_col) if type_col else None,
                "function": by_column.get(function_col) if function_col else None,
            }
        )
    machines.sort(key=lambda m: str(m["name"] or ""))
    return machines


def list_machines_for_write(
    pool_manager: ConnectionPoolManager,
    db_connection_id: int,
    machines_table: str | None = None,
) -> list[dict[str, Any]]:
    """Установки приемника для выбора оператором (список по Name)."""
    stored_db, db_config = _resolve_db_connection(db_connection_id)
    table = _safe_table(machines_table or DEFAULT_MACHINES_TABLE)
    with pool_manager.checkout(db_connection_id, db_config) as db_adapter:
        return _load_write_machines(db_adapter, stored_db.kind, table)


def _resolve_machine(
    db_adapter: Any,
    dst_kind: str,
    table: str,
    machine_name: str,
) -> dict[str, Any]:
    """Установка оператора по Name -> Machine = machines.IP, M_Type = machines.M_Type."""
    machines = _load_write_machines(db_adapter, dst_kind, table)
    wanted = str(machine_name).strip()
    for machine in machines:
        if str(machine["name"] or "").strip() == wanted:
            return machine
    raise AppError(
        code="machine_not_found",
        message=f"Установка '{wanted}' не найдена в справочнике '{table}'",
        http_status=404,
    )


# ----------------------------------------------------------------Выполнение


def run_driver_write(
    *,
    run_id: int,
    pool_manager: ConnectionPoolManager,
    driver: str,
    file_connection_id: int,
    file_table: str,
    db_connection_id: int,
    table_overrides: dict[str, str] | None = None,
    machine_name: str | None = None,
    user: str,
    stop_event: Any = None,
) -> dict[str, Any]:
    """Выполняет прогон драйверной записи файла в БД.

    Общая схема каждого драйвера Main: чтение строк источника, приписывание
    метаданных файла к строкам (addFilesData), INSERT в таблицы приемника с
    автосозданием, затем служебные записи (saunders/files/Run_files) и
    строка в журнал прогона. Любая ошибка завершает прогон статусом error.

    Значения Machine и M_Type выбираются оператором по Name из справочника
    machines приемника: Machine = machines.IP, M_Type = machines.M_Type
    (для драйверов, пишущих эти колонки, выбор обязателен).
    """
    if driver not in DRIVERS:
        raise AppError(
            code="unknown_driver",
            message=f"Неизвестный драйвер: {driver!r}",
            http_status=400,
        )

    stats: dict[str, Any] = {
        "rows": 0,
        "tables_written": 0,
        "tables_created": [],
        "files_row": False,
        "saunders_row": False,
        "run_files_row": False,
        "ms_files_row": False,
        "duration_ms": 0,
    }
    started = monotonic()
    tables = _resolve_tables(driver, table_overrides)

    try:
        stored_file, file_config = _resolve_file_connection(file_connection_id, driver)
        stored_db, db_config = _resolve_db_connection(db_connection_id)

        driver_log(
            run_id,
            f"Прогон #{run_id} драйвера «{DRIVERS[driver]['label']}» запущен: "
            f"{stored_file.name}.{file_table} → {stored_db.name} "
            f"(пользователь {user})",
            phase="start",
            status="running",
        )
        if table_overrides:
            changed = {k: tables[k] for k, v in table_overrides.items() if k in tables and v}
            if changed:
                driver_log(
                    run_id,
                    "Имена таблиц оператора: " + ", ".join(f"{k}={v}" for k, v in changed.items()),
                    phase="prepare",
                    level="warning",
                )

        file_meta = _collect_file_meta(stored_file, file_config, file_table, driver)
        stats["file_name"] = file_meta["name"]
        stats["file_size"] = file_meta["size"]
        stats["file_md5"] = file_meta["md5"]
        driver_log(
            run_id,
            f"Файл: {file_meta['name']}, {file_meta['size']} байт, MD5 {file_meta['md5']}",
            phase="prepare",
        )

        with pool_manager.checkout(db_connection_id, db_config) as db_adapter:
            if stored_db.read_only:
                raise AppError(
                    code="read_only_target",
                    message="Подключение приемника открыто в режиме только для чтения",
                    http_status=400,
                )
            dst_kind = stored_db.kind

            # Установка оператора: Machine = machines.IP, M_Type = machines.M_Type
            machine: dict[str, Any] | None = None
            selected = str(machine_name or "").strip()
            if DRIVERS[driver].get("machine_columns") or selected:
                if not selected:
                    raise AppError(
                        code="machine_not_selected",
                        message=(
                            "Не выбрана установка: значения Machine (IP) и M_Type "
                            "берутся из справочника machines - выберите установку по Name"
                        ),
                        http_status=400,
                    )
                machine = _resolve_machine(
                    db_adapter, dst_kind, tables.get("machines", DEFAULT_MACHINES_TABLE), selected
                )
                stats["machine_name"] = machine["name"]
                stats["Machine"] = machine["ip"]
                stats["M_Type"] = machine["m_type"]
                driver_log(
                    run_id,
                    f"Установка оператора: {machine['name']} -> "
                    f"Machine={machine['ip']}, M_Type={machine['m_type']}",
                    phase="prepare",
                )

            if driver in ("kh7700", "tts100"):
                _write_dbf_driver(
                    run_id,
                    driver,
                    tables,
                    file_meta,
                    db_adapter,
                    dst_kind,
                    stats,
                    stop_event,
                    user,
                    machine,
                )
            elif driver == "w2200":
                _write_w2200(
                    run_id,
                    tables,
                    file_meta,
                    db_adapter,
                    dst_kind,
                    stats,
                    stop_event,
                    user,
                )
            elif driver == "saunders":
                _write_saunders(
                    run_id,
                    tables,
                    file_meta,
                    db_adapter,
                    dst_kind,
                    stats,
                    stop_event,
                    user,
                    machine,
                )

        stats["duration_ms"] = int((monotonic() - started) * 1000)
        status = "ok"
        message = (
            f"Драйвер «{DRIVERS[driver]['label']}»: записано строк {stats['rows']}, "
            f"таблиц {stats['tables_written']}"
            f" (создано {len(stats['tables_created'])}) за {stats['duration_ms']} мс"
        )
        driver_log(
            run_id,
            f"Прогон #{run_id} завершен: {message}",
            phase="finish",
            status="ok",
            stats=dict(stats),
        )
        finish_driver_run(run_id, status=status, message=message, stats=dict(stats))
        log_operation(
            user=user,
            connection_id=db_connection_id,
            action="driver_write",
            object_name=f"{stored_file.name}.{file_table} ({driver})",
            details={"driver": driver, **dict(stats)},
            rows_affected=stats["rows"],
            duration_ms=stats["duration_ms"],
        )
        return {"run_id": run_id, "status": status, "stats": dict(stats), "message": message}

    except AppError as exc:
        _finish_driver_error(
            run_id,
            stats,
            started,
            str(exc),
            "stopped" if exc.code == "bridge_cancelled" else "error",
        )
        raise
    except Exception as exc:
        _finish_driver_error(run_id, stats, started, f"{type(exc).__name__}: {exc}", "error")
        raise


def _finish_driver_error(
    run_id: int, stats: dict[str, Any], started: float, message: str, status: str
) -> None:
    stats = dict(stats)
    stats["duration_ms"] = int((monotonic() - started) * 1000)
    driver_log(
        run_id,
        f"Прогон #{run_id} прерван: {message}",
        level="error",
        phase="finish",
        status=status,
        stats=stats,
    )
    finish_driver_run(run_id, status=status, message=message, stats=stats)


# ----------------------------------------------------------------Метаданные файла


def _collect_file_meta(stored_file, file_config, file_table: str, driver: str) -> dict[str, Any]:
    """Имя, размер и MD5 файла источника (как filename-HashMap в Main)."""
    folder = str((file_config.params or {}).get("folder_path") or file_config.file_path or "")
    stem = Path(str(file_table)).stem
    candidates = [
        Path(folder) / f"{stem}.dbf",
        Path(folder) / f"{stem}.mdt",
        Path(folder) / f"{stem}.mdb",
        Path(folder) / f"{stem}.accdb",
        Path(folder) / f"{stem}{Path(str(file_table)).suffix}",
        Path(str(file_table)),
    ]
    found = None
    for candidate in candidates:
        if candidate.exists():
            found = candidate
            break
    if found is None:
        # файловая сторона может быть staging sqlite: метаданные из params
        params = stored_file.params or {}
        if params.get("staging"):
            return {
                "name": params.get("original_filename") or stored_file.name,
                "size": int(params.get("size_bytes") or 0),
                "md5": "-",
                "path": None,
            }
        raise AppError(
            code="file_not_found",
            message=f"Файл '{file_table}' не найден в '{folder}'",
            http_status=404,
        )
    return {
        "name": found.name,
        "size": found.stat().st_size,
        "md5": _md5_of_file(found),
        "path": found,
    }


# ----------------------------------------------------------------Общие приемники


def _ensure_table(
    db_adapter: Any,
    dst_kind: str,
    table: str,
    columns: list[tuple[str, str]],
) -> bool:
    """Создает таблицу, если ее нет (как SaveIntoBase.create без движка).

    columns: [(имя, тип MySQL-подобный)]. Возвращает True, если создана.
    """
    existing = {t.name.casefold() for t in db_adapter.list_tables()}
    if table.casefold() in existing:
        return False
    defs = ", ".join(f"{quote_ident(dst_kind, name)} {ddl}" for name, ddl in columns)
    db_adapter.execute(f"CREATE TABLE {quote_ident(dst_kind, table)} ({defs})")
    return True


def _insert_rows(
    db_adapter: Any,
    dst_kind: str,
    table: str,
    rows: list[dict[str, Any]],
) -> int:
    """INSERT строк (dict имя->значение) пакетами, как insertByBlock(500)."""
    written = 0
    if not rows:
        return 0
    names = list(rows[0].keys())
    insert_sql = (
        f"INSERT INTO {quote_ident(dst_kind, table)} ("
        + ", ".join(quote_ident(dst_kind, n) for n in names)
        + ") VALUES ("
        + ", ".join(placeholder(dst_kind) for _ in names)
        + ")"
    )
    batch: list[tuple[Any, ...]] = []
    for row in rows:
        batch.append(tuple(_param_value(row.get(name)) for name in names))
        if len(batch) >= 500:
            _executemany(db_adapter, insert_sql, batch)
            written += len(batch)
            batch.clear()
    if batch:
        _executemany(db_adapter, insert_sql, batch)
        written += len(batch)
    return written


def _executemany(db_adapter: Any, sql: str, batch: list[tuple[Any, ...]]) -> None:
    """executemany через адаптер: MySQL-адаптер умеет execute по одной."""
    for params in batch:
        db_adapter.execute(sql, list(params))


def _param_value(value: Any) -> Any:
    """Значение к параметру драйвера (как st.setString в Main - строки)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, memoryview):
        return bytes(value)
    return value


# ----------------------------------------------------------------KH7700 / TTS100


def _write_dbf_driver(
    run_id: int,
    driver: str,
    tables: dict[str, str],
    file_meta: dict[str, Any],
    db_adapter: Any,
    dst_kind: str,
    stats: dict[str, Any],
    stop_event: Any,
    user: str,
    machine: dict[str, Any] | None = None,
) -> None:
    """KH7700/TTS100: драйверы DBFWrite/MDTWrite_1 (CopyDBF).

    Построчная запись .dbf/.mdt в таблицу данных; к каждой строке
    приписываются метаданные файла (addFilesData); затем dbWrite (saunders),
    FilesUpdate (WriteBD=1) и WriteToMSFiles (zip копия данных).
    Machine и M_Type строк - из установки, выбранной оператором
    (machines.IP / machines.M_Type).
    """
    path = file_meta["path"]
    codepage = "cp1251"  # кодировка DBF-файлов установок
    table_data = tables["data"]
    machine_ip = machine["ip"] if machine else driver.upper()
    machine_m_type = machine["m_type"] if machine else driver.upper()

    driver_log(
        run_id,
        f"Чтение {path.name} как DBF (кодировка {codepage}) в таблицу {table_data}",
        phase="read",
    )
    tbl = dbf.Table(str(path), codepage=codepage)
    tbl.open(mode=dbf.READ_ONLY)
    rows: list[dict[str, Any]] = []
    try:
        field_names = [str(fn) for fn in tbl.field_names]
        driver_log(
            run_id,
            f"Полей DBF: {len(field_names)} ({', '.join(field_names[:8])}"
            + ("..." if len(field_names) > 8 else "")
            + ")",
            phase="read",
        )
        for _idx, rec in enumerate(tbl):
            if stop_event is not None and stop_event.is_set():
                raise AppError(
                    code="bridge_cancelled",
                    message="Прогон остановлен пользователем",
                    http_status=409,
                )
            if dbf.is_deleted(rec):
                continue
            row: dict[str, Any] = {}
            for fn in field_names:
                value = rec[fn]
                if isinstance(value, str):
                    value = value.rstrip()
                row[fn] = _param_value(value)
            # addFilesData: метаданные файла в каждой строке (как в Main);
            # Machine/M_Type - установка оператора (machines.IP / machines.M_Type)
            row["FileName"] = file_meta["name"]
            row["FileSize"] = file_meta["size"]
            row["File_ID"] = run_id
            row["File_MD5"] = file_meta["md5"]
            row["M_Type"] = machine_m_type
            row["Machine"] = machine_ip
            rows.append(row)
    finally:
        tbl.close()

    driver_log(run_id, f"Прочитано строк: {len(rows)}", phase="read")

    # Таблица данных: колонки по полям DBF + метаданные (все TEXT/DOUBLE)
    columns: list[tuple[str, str]] = []
    if rows:
        sample = rows[0]
        for name, value in sample.items():
            columns.append((name, _mysql_type_for(value)))
    created = _ensure_table(db_adapter, dst_kind, table_data, columns)
    if created:
        stats["tables_created"].append(table_data)
        driver_log(
            run_id,
            f"Создана таблица {table_data} ({len(columns)} колонок)",
            phase="schema",
            level="warning",
        )
    written = _insert_rows(db_adapter, dst_kind, table_data, rows)
    stats["rows"] = written
    stats["tables_written"] += 1
    driver_log(
        run_id,
        f"Таблица {table_data}: записано {written} строк",
        phase="writing",
    )

    # dbWrite: строка в saunders (FileName, Size, Machine, File_ID, Date)
    _write_saunders_row(run_id, tables, file_meta, db_adapter, dst_kind, stats, driver, machine)
    # FilesUpdate: флаг WriteBD=1 (файл внесен в БД)
    _mark_files_written(run_id, tables, file_meta, db_adapter, dst_kind, stats, driver, machine)
    # WriteToMSFiles: копия строк в MS_Files (zip)
    _write_ms_files(run_id, tables, file_meta, db_adapter, dst_kind, stats, rows, machine)


def _mysql_type_for(value: Any) -> str:
    """Простой тип колонки по значению образца (драйверы Main писали строки)."""
    if isinstance(value, bool):
        return "TINYINT(1)"
    if isinstance(value, int):
        return "BIGINT"
    if isinstance(value, float):
        return "DOUBLE"
    if isinstance(value, (bytes, bytearray)):
        return "BLOB"
    return "TEXT"


# ----------------------------------------------------------------W2200


def _write_w2200(
    run_id: int,
    tables: dict[str, str],
    file_meta: dict[str, Any],
    db_adapter: Any,
    dst_kind: str,
    stats: dict[str, Any],
    stop_event: Any,
    user: str,
) -> None:
    """W2200: драйвер WriteRunsW2200 - 7 таблиц Access -> Runs_<имя>.

    К каждой строке добавляется Runs_ID (номер прогона в нашей версии);
    перед вставкой строки прогона удаляются (delete by Runs_ID) - как в Main.
    """
    with pool_source_connection(file_meta, "mdb") as src_adapter:
        # порядок таблиц как в NPK2ServerConstants.W2200Tables
        for source_name in W2200_SOURCE_TABLES:
            if stop_event is not None and stop_event.is_set():
                raise AppError(
                    code="bridge_cancelled",
                    message="Прогон остановлен пользователем",
                    http_status=409,
                )
            target_key = f"runs_{source_name.lower().replace(' ', '_')}"
            target_table = tables[target_key]
            driver_log(
                run_id,
                f"Таблица Access «{source_name}» → {target_table}",
                phase="read",
            )
            src_columns = src_adapter.list_columns(source_name)
            if not src_columns:
                driver_log(
                    run_id,
                    f"Таблица «{source_name}» отсутствует в файле - пропущена",
                    level="warning",
                    phase="read",
                )
                continue
            result = src_adapter.select(f"SELECT * FROM {quote_ident('sqlite', source_name)}")
            rows: list[dict[str, Any]] = []
            for values in result.rows:
                row = {
                    col.name: _param_value(v) for col, v in zip(src_columns, values, strict=False)
                }
                row["Runs_ID"] = run_id  # Runs_ID, как в драйвере
                rows.append(row)
            driver_log(
                run_id,
                f"Строк в «{source_name}»: {len(rows)}",
                phase="read",
            )

            columns = [
                (c.name, _mysql_type_for(None if not rows else rows[0].get(c.name)))
                for c in src_columns
            ]
            columns.append(("Runs_ID", "BIGINT"))
            created = _ensure_table(db_adapter, dst_kind, target_table, columns)
            if created:
                stats["tables_created"].append(target_table)
            # sav.delete("Runs_ID", Runs_ID): строки прогона заменяются
            db_adapter.execute(
                f"DELETE FROM {quote_ident(dst_kind, target_table)} "
                f"WHERE {quote_ident(dst_kind, 'Runs_ID')} = {int(run_id)}"
            )
            written = _insert_rows(db_adapter, dst_kind, target_table, rows)
            stats["rows"] += written
            stats["tables_written"] += 1
            driver_log(
                run_id,
                f"Таблица {target_table}: записано {written} строк",
                phase="writing",
            )

    # WriteRunsFiles.UpdateTable: MD5/Size/Date -> Run_files
    _write_run_files_row(run_id, tables, file_meta, db_adapter, dst_kind, stats)


def pool_source_connection(file_meta: dict[str, Any], kind: str):
    """Открывает адаптер к файлу источника (mdb через конфиг подключения).

    Возвращает контекстный менеджер; в Main эту роль выполнял
    ConnectAccess.ConnectAccessFile.
    """
    from app.db.adapters.base import ConnectionConfig, create_adapter

    path = file_meta["path"]
    config = ConnectionConfig(
        kind=kind,
        file_path=str(path),
        params={"file_path": str(path)},
    )
    adapter = create_adapter(config)
    adapter.connect()
    return _SourceAdapterScope(adapter)


class _SourceAdapterScope:
    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter

    def __enter__(self) -> Any:
        return self.adapter

    def __exit__(self, *exc: Any) -> None:
        try:
            self.adapter.close()
        except Exception:
            logger.exception("Не удалось закрыть адаптер файла источника")


# ----------------------------------------------------------------Saunders

# Карта таблиц Saunders: источник Access -> ключ таблицы драйвера
SAUNDERS_TABLE_MAP = {
    "Crystal Data": "crystal_data",
    "Configuration": "configuration",
    "Post Process Data": "post_process_data",
    "Setup Data": "setup_data",
    "Setup File Headers": "setup_file_headers",
    "Temperature Table": "temperature_table",
}


def _write_saunders(
    run_id: int,
    tables: dict[str, str],
    file_meta: dict[str, Any],
    db_adapter: Any,
    dst_kind: str,
    stats: dict[str, Any],
    stop_event: Any,
    user: str,
    machine: dict[str, Any] | None = None,
) -> None:
    """Saunders: драйвер MdbWrite.copyDBSaunders - 6 таблиц Access -> MySQL.

    Колонки Saunders-схемы нормализуются (как writeCrystalData: strQCStatus...
    префиксы колонок Access Crystal Data), к строкам добавляются метаданные
    файла (Name, Size, Machine, MD5, M_Type, File_ID). Machine и M_Type -
    из установки, выбранной оператором (machines.IP / machines.M_Type).
    """
    machine_ip = machine["ip"] if machine else "Saunders"
    machine_m_type = machine["m_type"] if machine else "Saunders"
    with pool_source_connection(file_meta, "mdb") as src_adapter:
        available = {t.name for t in src_adapter.list_tables()}
        for source_name, target_key in SAUNDERS_TABLE_MAP.items():
            if stop_event is not None and stop_event.is_set():
                raise AppError(
                    code="bridge_cancelled",
                    message="Прогон остановлен пользователем",
                    http_status=409,
                )
            target_table = tables[target_key]
            if source_name not in available:
                driver_log(
                    run_id,
                    f"Таблица «{source_name}» отсутствует в файле - пропущена",
                    level="warning",
                    phase="read",
                )
                continue
            src_columns = src_adapter.list_columns(source_name)
            result = src_adapter.select(f"SELECT * FROM {quote_ident('sqlite', source_name)}")
            rows: list[dict[str, Any]] = []
            for values in result.rows:
                row = {}
                for col, value in zip(src_columns, values, strict=False):
                    row[_saunders_column(col.name)] = _param_value(value)
                # метаданные файла в каждой строке (как в INSERT Saunders);
                # Machine/M_Type - установка оператора (machines.IP/M_Type)
                row["Name"] = file_meta["name"]
                row["Size"] = file_meta["size"]
                row["Machine"] = machine_ip
                row["MD5"] = file_meta["md5"]
                row["M_Type"] = machine_m_type
                row["File_ID"] = run_id
                rows.append(row)
            driver_log(
                run_id,
                f"«{source_name}»: {len(rows)} строк → {target_table}",
                phase="read",
            )
            columns = (
                [
                    (name, _mysql_type_for(rows[0].get(name)) if rows else "TEXT")
                    for name in rows[0].keys()
                ]
                if rows
                else [(c.name, "TEXT") for c in src_columns]
            )
            created = _ensure_table(db_adapter, dst_kind, target_table, columns)
            if created:
                stats["tables_created"].append(target_table)
            written = _insert_rows(db_adapter, dst_kind, target_table, rows)
            stats["rows"] += written
            stats["tables_written"] += 1
            driver_log(
                run_id,
                f"Таблица {target_table}: записано {written} строк",
                phase="writing",
            )

    # Итог драйвера: saunders-строка + флаг WriteBD в files
    _write_saunders_row(run_id, tables, file_meta, db_adapter, dst_kind, stats, "saunders", machine)
    _mark_files_written(run_id, tables, file_meta, db_adapter, dst_kind, stats, "saunders", machine)


def _saunders_column(name: str) -> str:
    """Нормализация имени колонки Saunders (str->strQCStatus, f->f...).

    В Main колонки Access маппились вручную в INSERT-списки; здесь имена
    берутся как есть, пробелы заменяются на подчеркивания.
    """
    return re.sub(r"\s+", "_", str(name)).strip()


# ----------------------------------------------------------------Служебные записи


def _write_saunders_row(
    run_id: int,
    tables: dict[str, str],
    file_meta: dict[str, Any],
    db_adapter: Any,
    dst_kind: str,
    stats: dict[str, Any],
    driver: str,
    machine: dict[str, Any] | None = None,
) -> None:
    """dbWrite: строка о файле в таблицу saunders (FileName, Size, Machine, File_ID, Date).

    Machine - IP установки, выбранной оператором (machines.IP).
    """
    table = tables.get("saunders")
    if not table:
        return
    machine_ip = machine["ip"] if machine else driver.upper()
    created = _ensure_table(
        db_adapter,
        dst_kind,
        table,
        [
            ("FileName", "TEXT"),
            ("Size", "BIGINT"),
            ("Machine", "TEXT"),
            ("File_ID", "BIGINT"),
            ("Date", "TEXT"),
        ],
    )
    if created:
        stats["tables_created"].append(table)
    date_value = datetime.now().strftime("%d.%m.%Y %H:%M:%S")  # формат ServerDate в Main
    _insert_rows(
        db_adapter,
        dst_kind,
        table,
        [
            {
                "FileName": file_meta["name"],
                "Size": file_meta["size"],
                "Machine": machine_ip,
                "File_ID": run_id,
                "Date": date_value,
            }
        ],
    )
    stats["saunders_row"] = True
    stats["tables_written"] += 1
    driver_log(run_id, f"Строка файла записана в saunders ({table})", phase="writing")


def _mark_files_written(
    run_id: int,
    tables: dict[str, str],
    file_meta: dict[str, Any],
    db_adapter: Any,
    dst_kind: str,
    stats: dict[str, Any],
    driver: str,
    machine: dict[str, Any] | None = None,
) -> None:
    """FilesUpdate: вставка/обновление флага WriteBD=1 в таблице files.

    В Main файл заранее попадал в files при приемке; здесь файл может быть
    записан без приема, поэтому вставляем строку (Name, Size, MD5, WriteBD=1,
    Date) либо обновляем флаг, если строка с таким MD5 уже есть.
    Machine_Type - тип установки, выбранной оператором (machines.M_Type).
    """
    table = tables.get("files")
    if not table:
        return
    machine_m_type = machine["m_type"] if machine else driver.upper()
    created = _ensure_table(
        db_adapter,
        dst_kind,
        table,
        [
            ("Name", "TEXT"),
            ("Size", "BIGINT"),
            ("MD5", "TEXT"),
            ("Time", "TEXT"),
            ("Complete", "TEXT"),
            ("ProgramID", "TEXT"),
            ("Machine_Type", "TEXT"),
            ("WriteBD", "TEXT"),
        ],
    )
    if created:
        stats["tables_created"].append(table)
    qualified = quote_ident(dst_kind, table)
    existing = db_adapter.select(
        f"SELECT 1 FROM {qualified} WHERE {quote_ident(dst_kind, 'MD5')} = "
        + (placeholder(dst_kind) if dst_kind == "mysql" else "?"),
        [file_meta["md5"]],
    )
    if existing.rows:
        db_adapter.execute(
            f"UPDATE {qualified} SET {quote_ident(dst_kind, 'WriteBD')} = '1' "
            f"WHERE {quote_ident(dst_kind, 'MD5')} = "
            + (placeholder(dst_kind) if dst_kind == "mysql" else "?"),
            [file_meta["md5"]],
        )
    else:
        _insert_rows(
            db_adapter,
            dst_kind,
            table,
            [
                {
                    "Name": file_meta["name"],
                    "Size": file_meta["size"],
                    "MD5": file_meta["md5"],
                    "Time": datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
                    "Complete": "1",
                    "ProgramID": "0",
                    "Machine_Type": machine_m_type,
                    "WriteBD": "1",
                }
            ],
        )
    stats["files_row"] = True
    driver_log(run_id, f"Таблица files: WriteBD=1 для {file_meta['name']}", phase="writing")


def _write_run_files_row(
    run_id: int,
    tables: dict[str, str],
    file_meta: dict[str, Any],
    db_adapter: Any,
    dst_kind: str,
    stats: dict[str, Any],
) -> None:
    """WriteRunsFiles.UpdateTable: MD5/Size/Date файла -> Run_files."""
    table = tables.get("run_files")
    if not table:
        return
    created = _ensure_table(
        db_adapter,
        dst_kind,
        table,
        [
            ("Name", "TEXT"),
            ("Size", "BIGINT"),
            ("MD5", "TEXT"),
            ("Date", "TEXT"),
        ],
    )
    if created:
        stats["tables_created"].append(table)
    qualified = quote_ident(dst_kind, table)
    existing = db_adapter.select(
        f"SELECT 1 FROM {qualified} WHERE {quote_ident(dst_kind, 'MD5')} = "
        + (placeholder(dst_kind) if dst_kind == "mysql" else "?"),
        [file_meta["md5"]],
    )
    if existing.rows:
        db_adapter.execute(
            f"UPDATE {qualified} SET {quote_ident(dst_kind, 'Size')} = "
            + (placeholder(dst_kind) if dst_kind == "mysql" else "?")
            + f", {quote_ident(dst_kind, 'Date')} = "
            + (placeholder(dst_kind) if dst_kind == "mysql" else "?")
            + f" WHERE {quote_ident(dst_kind, 'MD5')} = "
            + (placeholder(dst_kind) if dst_kind == "mysql" else "?"),
            [file_meta["size"], datetime.now().isoformat(timespec="seconds"), file_meta["md5"]],
        )
    else:
        _insert_rows(
            db_adapter,
            dst_kind,
            table,
            [
                {
                    "Name": file_meta["name"],
                    "Size": file_meta["size"],
                    "MD5": file_meta["md5"],
                    "Date": datetime.now().isoformat(timespec="seconds"),
                }
            ],
        )
    stats["run_files_row"] = True
    driver_log(run_id, f"Метаданные файла записаны в Run_files ({table})", phase="writing")


def _write_ms_files(
    run_id: int,
    tables: dict[str, str],
    file_meta: dict[str, Any],
    db_adapter: Any,
    dst_kind: str,
    stats: dict[str, Any],
    rows: list[dict[str, Any]],
    machine: dict[str, Any] | None = None,
) -> None:
    """WriteToMSFiles: копия данных файла в MS_Files (zip, как FilesUtils.ToZip).

    M_Type и Machine - из установки, выбранной оператором
    (machines.M_Type / machines.IP).
    """
    table = tables.get("ms_files")
    if not table:
        return
    machine_ip = machine["ip"] if machine else stats.get("Machine", "KH7700")
    machine_m_type = machine["m_type"] if machine else stats.get("M_Type", "KH7700")
    created = _ensure_table(
        db_adapter,
        dst_kind,
        table,
        [
            ("FileName", "TEXT"),
            ("FileSize", "BIGINT"),
            ("FileType", "TEXT"),
            ("File_MD5", "TEXT"),
            ("File_ID", "BIGINT"),
            ("M_Type", "TEXT"),
            ("Machine", "TEXT"),
            ("Data", "BLOB"),
        ],
    )
    if created:
        stats["tables_created"].append(table)
    # строки в csv, затем zip (сжатие, как ToZip)
    buffer = io.StringIO()
    if rows:
        names = list(rows[0].keys())
        buffer.write(";".join(names) + "\n")
        for row in rows:
            buffer.write(
                ";".join("" if row.get(n) is None else str(row.get(n)) for n in names) + "\n"
            )
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{MS_FILES_ZIP_PREFIX}_{run_id}.csv", buffer.getvalue())
    _insert_rows(
        db_adapter,
        dst_kind,
        table,
        [
            {
                "FileName": file_meta["name"],
                "FileSize": file_meta["size"],
                "FileType": "DBF",
                "File_MD5": file_meta["md5"],
                "File_ID": run_id,
                "M_Type": machine_m_type,
                "Machine": machine_ip,
                "Data": zip_buffer.getvalue(),
            }
        ],
    )
    stats["ms_files_row"] = True
    driver_log(
        run_id,
        f"Копия данных ({len(zip_buffer.getvalue())} байт zip) записана в MS_Files ({table})",
        phase="writing",
    )
