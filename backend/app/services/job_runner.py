"""Выполнение заданий планировщика: защита от параллельного запуска, запуск, журнал (P5.3)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import datetime
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.service_db import open_service_db, service_db_session
from app.services.audit import log_error, log_operation
from app.services.connections import get_connection_config
from app.services.events import publish_event
from app.services.jobs import JobRecord, get_job
from app.services.queries import execute_query, execute_script, split_script_statements
from app.services.query_safety import ensure_where_safety

logger = logging.getLogger(__name__)

_VALID_RUN_STATUSES = ("running", "ok", "error", "cancelled")


def try_start_job_run(job_id: int, db_path: Any = None) -> int | None:
    """Атомарно регистрирует запуск задания.

    Возвращает идентификатор job_runs или None, если задание уже выполняется
    (защита от параллельного запуска одного задания, работает и между воркерами).
    """
    conn = open_service_db(db_path)
    try:
        conn.isolation_level = None  # явное управление транзакцией
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT id FROM job_runs WHERE job_id = ? AND status = 'running'",
                (job_id,),
            ).fetchone()
            if row is not None:
                conn.execute("ROLLBACK")
                return None
            cur = conn.execute(
                "INSERT INTO job_runs (job_id, status) VALUES (?, 'running')",
                (job_id,),
            )
            run_id = int(cur.lastrowid)
            conn.execute("COMMIT")
            return run_id
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def finish_job_run(
    run_id: int,
    *,
    status: str,
    message: str | None = None,
    stats: dict[str, Any] | None = None,
    db_path: Any = None,
) -> None:
    """Завершает запись job_runs: конец, статус, сообщение, статистика."""
    if status not in _VALID_RUN_STATUSES:
        status = "error"
    stats_text = json.dumps(stats, ensure_ascii=False) if stats else None
    with service_db_session(db_path) as conn:
        conn.execute(
            "UPDATE job_runs SET finished_at = datetime('now'), status = ?, message = ?, "
            "stats = ? WHERE id = ?",
            (status, message, stats_text, run_id),
        )


def fail_stale_runs(db_path: Any = None) -> int:
    """Помечает зависшие записи running как ошибки (перезапуск сервера)."""
    with service_db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE job_runs SET finished_at = datetime('now'), status = 'error', "
            "message = 'Прервано: сервер перезапущен во время выполнения' "
            "WHERE status = 'running'"
        )
        return int(cur.rowcount)


def execute_job_payload(
    job: JobRecord,
    pool_manager: Any,
    db_path: Any = None,
) -> dict[str, Any]:
    """Выполняет полезную нагрузку задания (запрос, сценарий, синхронизацию)."""
    if job.type == "sync":
        from app.services.sync_engine import run_sync_by_task_id

        # синхронизация по расписанию: движок Этапа 6 пишет свой журнал
        # sync_runs/sync_details, задание фиксирует сводку в job_runs
        return run_sync_by_task_id(
            job.payload["sync_task_id"],
            pool_manager,
            db_path=db_path,
            user="scheduler",
        )
    if job.type == "cross_sync":
        from app.services.cross_sync import run_cross_sync_job

        # перекрестная синхронизация MSSQL <-> MySQL по расписанию (Этап 14):
        # каждая таблица пишет отдельную запись cross_sync_runs и отдельный
        # живой лог, задание фиксирует сводку в job_runs
        return run_cross_sync_job(
            job.payload,
            pool_manager,
            db_path=db_path,
            user="scheduler",
        )
    if job.type == "file_archive":
        from app.services.file_archive import run_file_archive_job

        # архивация файлов установок по расписанию (вкладка «Архив файлов»):
        # сервис пишет operation_log/error_log (Rocket.Chat - category
        # file_archive), задание фиксирует сводку в job_runs
        return run_file_archive_job(
            job.payload,
            pool_manager,
            connection_id=job.connection_id,
            db_path=db_path,
            user="scheduler",
        )
    config = get_connection_config(job.connection_id, db_path=db_path)

    if job.type == "query":
        sql = str(job.payload["sql"])
        # Задание выполняется без ручного подтверждения, поэтому защита
        # UPDATE/DELETE без WHERE та же, что и в режиме SQL-запросов (P3.11,
        # P8.4): подтверждение хранится в payload (confirm_no_where).
        ensure_where_safety(
            split_script_statements(sql),
            confirm_no_where=bool(job.payload.get("confirm_no_where", False)),
        )
        result = execute_query(
            pool_manager=pool_manager,
            connection_id=job.connection_id,
            config=config,
            sql=sql,
            limit=job.payload.get("limit"),
            timeout_ms=job.payload.get("timeout_ms"),
        )
        return {
            "kind": "query",
            "status": result.status,
            "row_count": result.row_count,
            "duration_ms": result.duration_ms,
            "message": result.message,
        }

    sql_script = str(job.payload["script"])
    ensure_where_safety(
        split_script_statements(sql_script),
        confirm_no_where=bool(job.payload.get("confirm_no_where", False)),
    )
    result = execute_script(
        pool_manager=pool_manager,
        connection_id=job.connection_id,
        config=config,
        sql=sql_script,
        timeout_ms=job.payload.get("timeout_ms"),
    )
    rows_affected = sum(
        item.row_count for item in result.results if item.status == "ok" and item.kind == "execute"
    )
    return {
        "kind": "script",
        "status": result.status,
        "total_statements": result.total_statements,
        "executed_statements": result.executed_statements,
        "rows_affected": rows_affected,
        "duration_ms": result.duration_ms,
        "message": (
            f"Операторов выполнено: {result.executed_statements} из {result.total_statements}"
        ),
    }


def complete_once_job(job_id: int, db_path: Any = None) -> None:
    """Отключает однократное задание после запуска (повторно не сработет)."""
    with service_db_session(db_path) as conn:
        conn.execute(
            "UPDATE jobs SET enabled = 0, next_run = NULL WHERE id = ? AND schedule_type = 'once'",
            (job_id,),
        )


def _parse_stats(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def list_job_runs(
    *,
    job_id: int | None = None,
    limit: int = 50,
    db_path: Any = None,
) -> list[dict[str, Any]]:
    """Возвращает последние запуски заданий (новые первыми) с именем задания."""
    safe_limit = max(1, min(limit, 500))
    with service_db_session(db_path) as conn:
        if job_id is not None:
            rows = conn.execute(
                "SELECT r.id, r.job_id, j.name AS job_name, r.started_at, r.finished_at, "
                "r.status, r.message, r.stats "
                "FROM job_runs r INNER JOIN jobs j ON j.id = r.job_id "
                "WHERE r.job_id = ? ORDER BY r.id DESC LIMIT ?",
                (job_id, safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT r.id, r.job_id, j.name AS job_name, r.started_at, r.finished_at, "
                "r.status, r.message, r.stats "
                "FROM job_runs r INNER JOIN jobs j ON j.id = r.job_id "
                "ORDER BY r.id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
    return [_run_row_to_dict(row) for row in rows]


def get_job_run(run_id: int, db_path: Any = None) -> dict[str, Any]:
    """Возвращает один запуск задания."""
    with service_db_session(db_path) as conn:
        row = conn.execute(
            "SELECT r.id, r.job_id, j.name AS job_name, r.started_at, r.finished_at, "
            "r.status, r.message, r.stats "
            "FROM job_runs r INNER JOIN jobs j ON j.id = r.job_id WHERE r.id = ?",
            (run_id,),
        ).fetchone()
    if row is None:
        raise AppError(
            code="job_run_not_found",
            message=f"Запуск задания id={run_id} не найден",
            http_status=404,
        )
    return _run_row_to_dict(row)


def _run_row_to_dict(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["stats"] = _parse_stats(item.get("stats"))
    started = _parse_sqlite_ts(item.get("started_at"))
    finished = _parse_sqlite_ts(item.get("finished_at"))
    item["duration_ms"] = (
        int((finished - started).total_seconds() * 1000)
        if started is not None and finished is not None
        else None
    )
    return item


def _parse_sqlite_ts(text: Any) -> datetime | None:
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S+00:00", "%Y-%m-%dT%H:%M:%S"):
        with contextlib.suppress(ValueError):
            return datetime.strptime(str(text), fmt)
    return None


async def run_job_once(
    *,
    job_id: int,
    pool_manager: Any,
    db_path: Any = None,
    manual: bool = False,
    pre_run_id: int | None = None,
    user: str = "scheduler",
) -> dict[str, Any]:
    """Один запуск задания: guard, выполнение, запись результата, отключение once.

    pre_run_id - уже зарегистрированный запуск (ручной запуск из API: запись
    создается эндпоинтом, чтобы сразу вернуть идентификатор клиенту).
    Возвращает сводку: run_id, status (ok | error | skipped), message, stats.
    Исключения не пробрасывает: ошибка записывается в job_runs.
    """
    try:
        job = await asyncio.to_thread(get_job, job_id, db_path)
    except AppError as exc:
        logger.warning("Задание id=%s не найдено при запуске: %s", job_id, exc.message)
        if pre_run_id is not None:
            await asyncio.to_thread(
                finish_job_run,
                pre_run_id,
                status="error",
                message=exc.message,
                db_path=db_path,
            )
        return {"job_id": job_id, "run_id": pre_run_id, "status": "error", "message": exc.message}

    run_id = (
        pre_run_id
        if pre_run_id is not None
        else await asyncio.to_thread(try_start_job_run, job_id, db_path)
    )
    if run_id is None:
        logger.info("Запуск задания id=%s пропущен: задание уже выполняется", job_id)
        return {
            "job_id": job_id,
            "run_id": None,
            "status": "skipped",
            "message": "Запуск пропущен: задание уже выполняется",
        }

    # Уведомление о начале запуска рассылается всем клиентам через ws_events (P5.9)
    await asyncio.to_thread(
        publish_event,
        {
            "type": "job_started",
            "job_id": job_id,
            "job_name": job.name,
            "run_id": run_id,
            "manual": manual,
        },
        db_path,
    )

    # Факт запуска фиксируется в operation_log (P5.10)
    await asyncio.to_thread(
        log_operation,
        user=user,
        connection_id=job.connection_id,
        action="job_run",
        object_name=job.name,
        details={
            "job_id": job.id,
            "run_id": run_id,
            "type": job.type,
            "schedule_type": job.schedule_type,
            "manual": manual,
        },
        db_path=db_path,
    )

    started = monotonic()
    try:
        stats = await asyncio.to_thread(execute_job_payload, job, pool_manager, db_path)
        wall_ms = int((monotonic() - started) * 1000)
        full_stats = {**stats, "wall_duration_ms": wall_ms, "manual": manual}
        run_status = "ok" if stats.get("status") == "ok" else "error"
        await asyncio.to_thread(
            finish_job_run,
            run_id,
            status=run_status,
            message=stats.get("message"),
            stats=full_stats,
            db_path=db_path,
        )
        logger.info(
            "Задание id=%s (%s) выполнено: статус=%s, %s мс",
            job_id,
            job.name,
            run_status,
            wall_ms,
        )
        result = {
            "job_id": job_id,
            "run_id": run_id,
            "status": run_status,
            "message": stats.get("message", ""),
            "stats": full_stats,
        }
        if run_status == "error":
            # Завершение ошибкой без исключения: изолированная ошибка SQL (P5.10)
            await asyncio.to_thread(
                log_error,
                user=user,
                connection_id=job.connection_id,
                source="jobs.run",
                message=str(stats.get("message") or "Задание завершилось ошибкой"),
                context={"job_id": job.id, "run_id": run_id, "manual": manual},
                db_path=db_path,
            )
    except Exception as exc:  # ошибка изолируется: планировщик продолжает работу
        wall_ms = int((monotonic() - started) * 1000)
        await asyncio.to_thread(
            finish_job_run,
            run_id,
            status="error",
            message=str(exc),
            stats={"wall_duration_ms": wall_ms, "manual": manual, "error": type(exc).__name__},
            db_path=db_path,
        )
        logger.exception("Задание id=%s (%s) завершилось ошибкой", job_id, job.name)
        # Ошибка задания пишется в error_log (P5.10)
        await asyncio.to_thread(
            log_error,
            user=user,
            connection_id=job.connection_id,
            source="jobs.run",
            message=str(exc),
            error_code=getattr(exc, "code", None),
            exc=exc,
            context={"job_id": job.id, "run_id": run_id, "manual": manual},
            db_path=db_path,
        )
        result = {
            "job_id": job_id,
            "run_id": run_id,
            "status": "error",
            "message": str(exc),
            "stats": {"wall_duration_ms": wall_ms, "manual": manual},
        }

    if job.schedule_type == "once":
        await asyncio.to_thread(complete_once_job, job_id, db_path)

    # Уведомление о результате рассылается всем клиентам через ws_events (P5.9)
    await asyncio.to_thread(
        publish_event,
        {
            "type": "job_finished",
            "job_id": job_id,
            "job_name": job.name,
            "run_id": run_id,
            "status": result["status"],
            "message": result.get("message", ""),
            "manual": manual,
            "duration_ms": (result.get("stats") or {}).get("wall_duration_ms"),
        },
        db_path,
    )
    return result
