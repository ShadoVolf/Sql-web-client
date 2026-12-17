"""Автоинициализация служебной БД при первом старте сервера (P0.7).

DDL хранится в docs/schema.sql; скрипт идемпотентен (CREATE IF NOT EXISTS),
поэтому запуск повторяется безопасно.

Миграции пересоздают таблицы безопасным паттерном «создать копию ->
перенести данные -> удалить старую -> переименовать копию». Переносить
имя на старую таблицу (ALTER TABLE ... RENAME TO ..._legacy) нельзя:
SQLite при переименовании переписывает внешние ключи ссылающихся таблиц
(sync_details и job_runs) на имя ..._legacy, и после удаления legacy
таблицы в них остается висячая ссылка - любой INSERT/DELETE падает с
«no such table: main.<имя>_legacy» (баг 1.9, исправлен в 1.10).
"""

import logging
import sqlite3
from pathlib import Path

from app.core.config import get_settings

logger = logging.getLogger(__name__)


_SYNC_RUNS_DDL = """CREATE TABLE IF NOT EXISTS sync_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_task_id  INTEGER NOT NULL REFERENCES sync_tasks (id) ON DELETE CASCADE,
    started_at    TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at   TEXT,
    mode          TEXT    NOT NULL,
    status        TEXT    NOT NULL DEFAULT 'running'
                  CHECK (status IN ('running', 'ok', 'error', 'dry_run', 'stopped')),
    message       TEXT,
    stats         TEXT
)"""

_JOBS_DDL = """CREATE TABLE IF NOT EXISTS jobs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT    NOT NULL UNIQUE,
    enabled        INTEGER NOT NULL DEFAULT 1,
    type           TEXT    NOT NULL CHECK (type IN ('query', 'script', 'sync', 'cross_sync', 'file_archive')),
    connection_id  INTEGER REFERENCES connections (id) ON DELETE CASCADE,
    payload        TEXT    NOT NULL DEFAULT '{}',
    schedule_type  TEXT    NOT NULL CHECK (schedule_type IN ('once', 'cron', 'interval')),
    schedule_value TEXT    NOT NULL,
    next_run       TEXT,
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
)"""

_SYNC_DETAILS_DDL = """CREATE TABLE IF NOT EXISTS sync_details (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_run_id INTEGER NOT NULL REFERENCES sync_runs (id) ON DELETE CASCADE,
    ts          TEXT    NOT NULL DEFAULT (datetime('now')),
    level       TEXT    NOT NULL DEFAULT 'info' CHECK (level IN ('info', 'warning', 'error')),
    row_key     TEXT,
    action      TEXT,
    message     TEXT
)"""


def _rebuild_table(
    conn: sqlite3.Connection,
    table: str,
    ddl: str,
    copy_columns: list[str] | None = None,
) -> None:
    """Пересоздает таблицу по DDL, сохраняя данные (безопасный паттерн).

    Новый экземпляр создается под временным именем, данные переносятся,
    старая таблица удаляется, копия переименовывается обратно. Имя исходной
    таблицы никуда не «переезжает», поэтому внешние ключи ссылающихся
    таблиц остаются корректными. Выполнять при foreign_keys=OFF.
    """
    temp = f"{table}__rebuild"
    conn.execute(f"DROP TABLE IF EXISTS {temp}")
    create_sql = ddl.replace(
        f"CREATE TABLE IF NOT EXISTS {table}",
        f"CREATE TABLE {temp}",
        1,
    )
    if create_sql == ddl:  # DDL без IF NOT EXISTS - на случай будущих правок
        create_sql = ddl.replace(f"CREATE TABLE {table}", f"CREATE TABLE {temp}", 1)
    if create_sql == ddl:
        raise ValueError(f"DDL таблицы {table} не содержит CREATE TABLE {table}")
    conn.execute(create_sql)
    columns = copy_columns or [
        row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    ]
    if columns:
        column_list = ", ".join(columns)
        conn.execute(f"INSERT INTO {temp} ({column_list}) SELECT {column_list} FROM {table}")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {temp} RENAME TO {table}")


def _table_check_mentions(table: str, needle: str, conn: sqlite3.Connection) -> bool:
    """Есть ли в CHECK-констрейнте (или SQL) таблицы подстрока needle."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if row is None:
        return False
    sql = str(row[0] or "")
    return bool(sql) and needle in sql


def _migrate_sync_runs_stopped_status(conn: sqlite3.Connection) -> None:
    """Пересоздает sync_runs, если старый CHECK не пропускает статус stopped.

    Статус stopped появился с остановкой синхронизации в процессе (Этап 12);
    CHECK-констрейнт в старых установках отклонил бы его на UPDATE.
    Пересоздание сохраняет данные и не трогает внешние ключи sync_details
    (см. докстринг модуля про безопасный паттерн).
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'sync_runs'"
    ).fetchone()
    if row is None:
        return
    sql = str(row[0] or "")
    if not sql or "'stopped'" in sql:
        return
    columns = [
        "id",
        "sync_task_id",
        "started_at",
        "finished_at",
        "mode",
        "status",
        "message",
        "stats",
    ]
    _rebuild_table(conn, "sync_runs", _SYNC_RUNS_DDL, columns)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_runs_task ON sync_runs (sync_task_id)")
    logger.info("Миграция служебной БД: sync_runs допускает статус 'stopped'")


def _migrate_jobs_type_cross_sync(conn: sqlite3.Connection) -> None:
    """Пересоздает jobs, если CHECK не пропускает тип cross_sync (Этап 14).

    Тип cross_sync добавляет перекрестную синхронизацию MSSQL <-> MySQL
    в планировщик. SQLite не умеет менять CHECK через ALTER, поэтому таблица
    пересоздается безопасным паттерном с сохранением данных; внешние ключи
    job_runs остаются ссылаться на jobs.
    """
    if not _table_check_mentions("jobs", "type", conn):
        return
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
    ).fetchone()
    sql = str(row[0] or "")
    if not sql or "'cross_sync'" in sql:
        return
    _rebuild_table(conn, "jobs", _JOBS_DDL)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_next_run ON jobs (next_run)")
    logger.info("Миграция служебной БД: jobs допускает тип 'cross_sync'")


def _migrate_jobs_type_file_archive(conn: sqlite3.Connection) -> None:
    """Пересоздает jobs, если CHECK не пропускает тип file_archive.

    Тип file_archive добавляет архивацию файлов установок по расписанию
    (вкладка «Архив файлов», по образцу Transat_Archive): задание переносит
    строки данных в <таблица>_archive и ставит флаг Archive. Пересоздание -
    тот же безопасный паттерн, что и для cross_sync.
    """
    if not _table_check_mentions("jobs", "type", conn):
        return
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
    ).fetchone()
    sql = str(row[0] or "")
    if not sql or "'file_archive'" in sql:
        return
    _rebuild_table(conn, "jobs", _JOBS_DDL)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_next_run ON jobs (next_run)")
    logger.info("Миграция служебной БД: jobs допускает тип 'file_archive'")


def _repair_sync_details_legacy_fk(conn: sqlite3.Connection) -> None:
    """Чинит висячую ссылку sync_details -> sync_runs_legacy (баг 1.9).

    Миграция 1.9 переименовывала sync_runs в sync_runs_legacy: SQLite
    переписывал внешний ключ sync_details на REFERENCES sync_runs_legacy,
    после удаления legacy-таблицы любая запись в sync_details падала с
    «no such table: main.sync_runs_legacy». Здесь таблица пересоздается
    с корректной ссылкой на sync_runs, данные сохраняются.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'sync_details'"
    ).fetchone()
    if row is None:
        return
    sql = str(row[0] or "")
    if not sql or "sync_runs_legacy" not in sql:
        return
    columns = ["id", "sync_run_id", "ts", "level", "row_key", "action", "message"]
    _rebuild_table(conn, "sync_details", _SYNC_DETAILS_DDL, columns)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_details_run ON sync_details (sync_run_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_details_ts ON sync_details (ts)")
    logger.warning(
        "Миграция служебной БД: восстановлена ссылка sync_details -> sync_runs "
        "(повреждена миграцией версии 1.9); данные sync_details сохранены"
    )


def _repair_leftover_sync_runs_legacy(conn: sqlite3.Connection) -> None:
    """Убирает остаток таблицы sync_runs_legacy, если он остался (баг 1.9).

    Если sync_runs пуста (в том числе только что создана schema.sql), данные
    из legacy переносятся; если sync_runs уже содержит прогоны, legacy
    считается остатком и удаляется.
    """
    legacy = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'sync_runs_legacy'"
    ).fetchone()
    if legacy is None:
        return
    runs = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'sync_runs'"
    ).fetchone()
    if runs is None:
        conn.execute(_SYNC_RUNS_DDL)
    runs_count = int(conn.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0])
    if runs_count == 0:
        conn.execute(
            "INSERT INTO sync_runs (id, sync_task_id, started_at, finished_at, mode, "
            "status, message, stats) SELECT id, sync_task_id, started_at, finished_at, "
            "mode, status, message, stats FROM sync_runs_legacy"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_runs_task ON sync_runs (sync_task_id)")
        logger.warning("Миграция служебной БД: данные sync_runs_legacy перенесены в sync_runs")
    else:
        logger.warning(
            "Миграция служебной БД: удален остаток таблицы sync_runs_legacy "
            "(данные уже перенесены в sync_runs)"
        )
    conn.execute("DROP TABLE sync_runs_legacy")


def _migrate_service_db(conn: sqlite3.Connection) -> None:
    """Досыпает колонки, добавленные в schema.sql после первого релиза.

    CREATE TABLE IF NOT EXISTS не трогает существующие таблицы, поэтому новые
    колонки добавляются явными ALTER TABLE (идемпотентно, по списку колонок).
    Пересоздания таблиц (CHECK-констрейнты, ремонт ссылок) выполняются при
    foreign_keys=OFF: DROP родительской таблицы с включенными внешними ключами
    выполнял бы неявный DELETE и падал бы на ссылающихся строках. OFF
    устанавливается до транзакции (PRAGMA внутри транзакции - no-op).
    """
    conn.commit()
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            migrations: dict[str, list[tuple[str, str]]] = {
                # таблица: [(колонка, DDL-описание)]
                "sync_tasks": [("options", "TEXT NOT NULL DEFAULT '{}'")],
                "sync_runs": [("message", "TEXT")],
                # видимость подключений по ролям (P8.6): минимальная роль для доступа
                "connections": [("min_role", "TEXT NOT NULL DEFAULT 'viewer'")],
            }
            for table, columns in migrations.items():
                existing = {
                    row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if not existing:
                    continue  # таблицы еще нет - ее создаст schema.sql целиком
                for column, ddl in columns:
                    if column not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                        logger.info("Миграция служебной БД: %s.%s добавлена", table, column)
            # Ремонт поврежденных ссылок до пересозданий: сначала чиним
            # sync_details и остаток legacy, затем прочие пересоздания.
            _repair_leftover_sync_runs_legacy(conn)
            _repair_sync_details_legacy_fk(conn)
            _migrate_sync_runs_stopped_status(conn)
            _migrate_jobs_type_cross_sync(conn)
            _migrate_jobs_type_file_archive(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.commit()


def apply_schema(conn: sqlite3.Connection) -> None:
    """Создает служебные таблицы и индексы, если их еще нет."""
    settings = get_settings()
    schema_path = Path(settings.schema_path)
    if not schema_path.is_file():
        raise FileNotFoundError(f"Не найден файл схемы: {schema_path}")
    conn.executescript(schema_path.read_text(encoding="utf-8"))
    _migrate_service_db(conn)


def init_db() -> None:
    """Открывает служебную SQLite и применяет схему."""
    settings = get_settings()
    db_path = Path(settings.database_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        apply_schema(conn)
        conn.commit()
        logger.info("Служебная БД готова: %s", db_path)
    finally:
        conn.close()
